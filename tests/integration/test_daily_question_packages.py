"""Real PostgreSQL packages, activity transactions and public API ownership."""

# ruff: noqa: F811 (imported pytest fixtures)

import asyncio
import os
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import func, select, update
from test_exteriorization_postgres import (  # noqa: F401
    anyio_backend,
    due_now,
    rows,
    setup,
    store,
)

from src.adapters.storage.postgres.invitation_models import Invitation
from src.adapters.storage.postgres.invitation_question_models import (
    InvitationActivityReceipt,
    InvitationFeedback,
    InvitationInteractionRecord,
    InvitationOccurrence,
    InvitationTopic,
)
from src.adapters.storage.postgres.invitation_questions import QuestionTransaction
from src.adapters.storage.postgres.question_preparation_models import PersonalTopicDescription
from src.bootstrap.auth import require_authenticated
from src.bootstrap.invitations import get_invitations
from src.bootstrap.public_api import app
from src.bootstrap.settings import get_settings
from src.core.exteriorization.curated_questions import catalog_topics
from src.core.exteriorization.models import InvitationError
from src.core.exteriorization.question_contracts import (
    InvitationFeedbackChoice,
    InvitationInteractions,
)
from src.use_cases.exteriorization.configure_invitations import ConfigureInvitations
from src.use_cases.exteriorization.schedule_invitations import ScheduleInvitations

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.skipif(
        not os.getenv("INVITATIONS_TEST_DATABASE_URL"),
        reason="requires isolated PostgreSQL",
    ),
]


async def published(store):
    repo, owner, service, _ = await setup(store, devices=0)
    now = await due_now(repo, owner)
    assert await ScheduleInvitations(repo).execute(now) == 1
    row = (await rows(repo, Invitation, owner))[0]
    return repo, owner, service, await service.get_invitation(owner, row.id), now


async def test_restricted_topics_are_current_private_and_keep_distinct_statuses(store, monkeypatch):
    repo, (owner, other) = store
    now = datetime(2026, 12, 1, tzinfo=UTC)

    async def clock(_session):
        return now

    monkeypatch.setattr(repo, "now", clock)
    settings = get_settings().model_copy(update={"auth_session_secret": "synthetic-session-secret"})
    monkeypatch.setattr("src.bootstrap.auth.get_settings", lambda: settings)
    paused = InvitationTopic(
        id=uuid4(),
        user_id=owner,
        scope="personal",
        status="paused",
        restricted_at=now - timedelta(days=1),
        paused_until=now + timedelta(days=6),
    )
    closed = InvitationTopic(
        id=uuid4(),
        user_id=owner,
        scope="catalog",
        catalog_key="daily_01",
        status="closed",
        restricted_at=now - timedelta(days=2),
    )
    blocked = InvitationTopic(
        id=uuid4(),
        user_id=owner,
        scope="personal",
        status="do_not_prompt",
        restricted_at=now - timedelta(days=3),
    )
    async with repo.sessions.begin() as session:
        session.add_all(
            [
                paused,
                closed,
                blocked,
                InvitationTopic(
                    id=uuid4(),
                    user_id=owner,
                    scope="personal",
                    status="paused",
                    restricted_at=now - timedelta(days=7),
                    paused_until=now,
                ),
                InvitationTopic(id=uuid4(), user_id=owner, scope="personal", status="open"),
            ]
        )
        await session.flush()
        session.add(
            PersonalTopicDescription(topic_id=paused.id, label="Un tema personal", evidence=[])
        )

    app.dependency_overrides[get_invitations] = lambda: ConfigureInvitations(repo)
    path = "/exteriorization/topics/restricted"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        assert (await client.get(path)).status_code == 401
        app.dependency_overrides[require_authenticated] = lambda: SimpleNamespace(id=other)
        empty = await client.get(path, params={"user_id": str(owner)})
        assert empty.status_code == 200 and empty.json() == []

        app.dependency_overrides[require_authenticated] = lambda: SimpleNamespace(id=owner)
        response = await client.get(path)
        assert response.status_code == 200
        assert response.headers["Cache-Control"] == "no-store"
        items = response.json()
        assert [item["id"] for item in items] == [str(x.id) for x in (paused, closed, blocked)]
        assert [item["status"] for item in items] == ["paused", "closed", "do_not_prompt"]
        assert [item["label"] for item in items] == [
            "Un tema personal",
            "¿Cómo estuvo tu día?",
            "Tema sin nombre",
        ]
        assert set(items[0]) == {
            "id",
            "label",
            "status",
            "restricted_at",
            "paused_until",
            "revision",
        }
        assert datetime.fromisoformat(items[0]["paused_until"]) == paused.paused_until
        assert items[1]["paused_until"] is None
        assert (await client.get(path)).json() == items

        async with repo.sessions.begin() as session:
            await session.execute(
                update(InvitationTopic)
                .where(InvitationTopic.id == paused.id)
                .values(last_feedback_sequence=1)
            )
        assert (await client.get(path)).json()[0]["revision"] != items[0]["revision"]


def feedback(question, value="closed"):
    return InvitationFeedbackChoice(invitation_question_id=question.id, value=value)


@pytest.mark.parametrize("value", ["not_now", "closed", "do_not_prompt"])
async def test_topic_restore_is_owner_scoped_and_replays_without_erasing_new_feedback(store, value):
    repo, owner, service, invitation, _ = await published(store)
    _, (_, other) = store
    question = invitation.questions.question_groups[0].questions[1]
    await service.activity.feedback(owner, invitation.id, feedback(question, value), uuid4())
    headers = {"Idempotency-Key": str(uuid4())}
    app.dependency_overrides[get_invitations] = lambda: service

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        listing_path = "/exteriorization/topics/restricted"
        app.dependency_overrides[require_authenticated] = lambda: SimpleNamespace(id=owner)
        listed = await client.get(listing_path)
        assert listed.status_code == 200
        (topic,) = listed.json()
        path = f"/exteriorization/topics/{topic['id']}/restore"
        payload = {"revision": topic["revision"]}
        app.dependency_overrides[require_authenticated] = lambda: SimpleNamespace(id=other)
        assert (await client.get(listing_path)).json() == []
        foreign = await client.post(path, json=payload, headers=headers)
        assert foreign.status_code == 404 and foreign.json() == {
            "detail": "invitation_topic_not_found"
        }

        app.dependency_overrides[require_authenticated] = lambda: SimpleNamespace(id=owner)
        restored = await client.post(path, json=payload, headers=headers)
        assert restored.status_code == 200, restored.text
        result = restored.json()
        assert set(result) == {"id", "status", "revision", "restored_at", "restore_id"}
        assert result["id"] == topic["id"] and result["status"] == "open"
        assert result["revision"] != topic["revision"]
        assert (await client.get(listing_path)).json() == []

        await service.activity.feedback(owner, invitation.id, feedback(question, "closed"), uuid4())
        replay = await client.post(path, json=payload, headers=headers)
        assert replay.status_code == 200 and replay.json() == result
        (current,) = await service.restricted_topics(owner)
        assert current.status == "closed"
        stale = await client.post(path, json=payload, headers={"Idempotency-Key": str(uuid4())})
        assert stale.status_code == 409 and stale.json() == {"detail": "topic_restriction_changed"}
        conflict = await client.post(path, json={"revision": current.revision}, headers=headers)
        assert conflict.status_code == 409 and conflict.json() == {"detail": "idempotency_conflict"}
        assert await service.restricted_topics(owner) == (current,)

    async with repo.sessions() as session:
        receipts = (
            await session.scalars(
                select(InvitationActivityReceipt).where(
                    InvitationActivityReceipt.user_id == owner,
                    InvitationActivityReceipt.operation == "restore_topic",
                )
            )
        ).all()
        assert len(receipts) == 1
        assert receipts[0].response["previous_status"] == topic["status"]


async def test_topic_restore_rolls_back_with_its_receipt_and_can_retry(store, monkeypatch):
    _, owner, service, invitation, _ = await published(store)
    question = invitation.questions.question_groups[0].questions[1]
    await service.activity.feedback(owner, invitation.id, feedback(question), uuid4())
    (topic,) = await service.restricted_topics(owner)
    key = uuid4()
    save_receipt = QuestionTransaction.save_activity_receipt

    async def fail_after_flush(self, *args):
        await save_receipt(self, *args)
        raise RuntimeError("synthetic failure before commit")

    with monkeypatch.context() as replacement:
        replacement.setattr(QuestionTransaction, "save_activity_receipt", fail_after_flush)
        with pytest.raises(RuntimeError, match="synthetic failure before commit"):
            await service.activity.restore_topic(owner, topic.id, topic.revision, key)

    assert await service.restricted_topics(owner) == (topic,)
    restored = await service.activity.restore_topic(owner, topic.id, topic.revision, key)
    assert restored["status"] == "open"
    assert await service.restricted_topics(owner) == ()


@pytest.mark.parametrize("value", ["not_now", "closed", "do_not_prompt"])
async def test_undo_restore_preserves_the_previous_restriction_and_replays(store, value):
    _, owner, service, invitation, _ = await published(store)
    _, (_, other) = store
    question = invitation.questions.question_groups[0].questions[1]
    await service.activity.feedback(owner, invitation.id, feedback(question, value), uuid4())
    (before,) = await service.restricted_topics(owner)
    app.dependency_overrides[get_invitations] = lambda: service
    app.dependency_overrides[require_authenticated] = lambda: SimpleNamespace(id=owner)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        path = f"/exteriorization/topics/{before.id}/restore"
        restore = await client.post(
            path,
            json={"revision": before.revision},
            headers={"Idempotency-Key": str(uuid4())},
        )
        assert restore.status_code == 200, restore.text
        undo_path = f"{path}/{restore.json()['restore_id']}/undo"
        undo_key = {"Idempotency-Key": str(uuid4())}
        app.dependency_overrides[require_authenticated] = lambda: SimpleNamespace(id=other)
        foreign = await client.post(undo_path, headers=undo_key)
        assert foreign.status_code == 404
        assert foreign.json() == {"detail": "topic_restore_not_found"}

        app.dependency_overrides[require_authenticated] = lambda: SimpleNamespace(id=owner)
        undo = await client.post(undo_path, headers=undo_key)
        assert undo.status_code == 200, undo.text
        (after,) = await service.restricted_topics(owner)
        assert after.revision != before.revision
        assert after.model_dump(exclude={"revision"}) == before.model_dump(exclude={"revision"})
        assert undo.json() == {
            "id": str(after.id),
            "status": after.status,
            "revision": after.revision,
        }

        await service.activity.feedback(owner, invitation.id, feedback(question), uuid4())
        (newer,) = await service.restricted_topics(owner)
        replay = await client.post(undo_path, headers=undo_key)
        assert replay.json() == undo.json()
        stale = await client.post(undo_path, headers={"Idempotency-Key": str(uuid4())})
        assert stale.status_code == 409
        assert stale.json() == {"detail": "topic_restriction_changed"}
        assert await service.restricted_topics(owner) == (newer,)


async def test_undo_restore_does_not_revive_an_expired_pause(store, monkeypatch):
    repo, owner, service, invitation, _ = await published(store)
    question = invitation.questions.question_groups[0].questions[1]
    await service.activity.feedback(owner, invitation.id, feedback(question, "not_now"), uuid4())
    (topic,) = await service.restricted_topics(owner)
    restored = await service.activity.restore_topic(owner, topic.id, topic.revision, uuid4())

    async def expiry_clock(_session):
        return topic.paused_until

    monkeypatch.setattr(repo, "now", expiry_clock)
    with pytest.raises(InvitationError, match="topic_restriction_changed"):
        await service.activity.undo_topic_restore(
            owner, topic.id, UUID(restored["restore_id"]), uuid4()
        )
    assert await service.restricted_topics(owner) == ()


async def test_concurrent_restores_only_apply_one_decision(store):
    _, owner, service, invitation, _ = await published(store)
    question = invitation.questions.question_groups[0].questions[1]
    await service.activity.feedback(owner, invitation.id, feedback(question), uuid4())
    (topic,) = await service.restricted_topics(owner)

    async def restore():
        try:
            await service.activity.restore_topic(owner, topic.id, topic.revision, uuid4())
        except InvitationError as error:
            return error.code
        return "open"

    assert sorted(await asyncio.gather(restore(), restore())) == [
        "open",
        "topic_restriction_changed",
    ]


async def test_restore_at_exact_pause_expiry_requires_refresh(store, monkeypatch):
    repo, owner, service, invitation, _ = await published(store)
    question = invitation.questions.question_groups[0].questions[1]
    await service.activity.feedback(owner, invitation.id, feedback(question, "not_now"), uuid4())
    app.dependency_overrides[require_authenticated] = lambda: SimpleNamespace(id=owner)
    app.dependency_overrides[get_invitations] = lambda: service
    listing_path = "/exteriorization/topics/restricted"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        (topic,) = (await client.get(listing_path)).json()

        async def expiry_clock(_session):
            return datetime.fromisoformat(topic["paused_until"])

        monkeypatch.setattr(repo, "now", expiry_clock)
        result = await client.post(
            f"/exteriorization/topics/{topic['id']}/restore",
            json={"revision": topic["revision"]},
            headers={"Idempotency-Key": str(uuid4())},
        )
        assert result.status_code == 409
        assert result.json() == {"detail": "topic_restriction_changed"}
        assert (await client.get(listing_path)).json() == []


async def test_concurrent_close_cannot_be_lost_to_restore(store):
    _, owner, service, invitation, _ = await published(store)
    question = invitation.questions.question_groups[0].questions[1]
    await service.activity.feedback(owner, invitation.id, feedback(question, "not_now"), uuid4())
    (topic,) = await service.restricted_topics(owner)

    async def restore():
        try:
            return await service.activity.restore_topic(owner, topic.id, topic.revision, uuid4())
        except InvitationError as error:
            assert error.code == "topic_restriction_changed"
            return None

    await asyncio.gather(
        service.activity.feedback(owner, invitation.id, feedback(question, "closed"), uuid4()),
        restore(),
    )
    (current,) = await service.restricted_topics(owner)
    assert current.id == topic.id and current.status == "closed"


def shown(question, *, identifier=None, kind="shown"):
    return InvitationInteractions(
        events=[
            dict(
                event_id=identifier or uuid4(),
                invitation_question_id=question.id,
                kind=kind,
            )
        ]
    )


async def test_packages_are_persisted_and_public_read_keeps_push_question(store):
    repo, owner, service, invitation, _ = await published(store)
    package = invitation.questions
    assert len(package.question_groups) == 3
    assert all(len(group.questions) == 3 for group in package.question_groups)
    assert package.question == package.question_groups[0].questions[1].text
    app.dependency_overrides[require_authenticated] = lambda: SimpleNamespace(id=owner)
    app.dependency_overrides[get_invitations] = lambda: service
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="https://test"
    ) as client:
        result = await client.get(f"/exteriorization/invitations/{invitation.id}")
        assert result.status_code == 200
        body = result.json()
        assert body["question"] == invitation.question
        assert body["default_question_id"] == str(package.default_question_id)
        assert "topic_id" not in str(body) and "user_id" not in body
    repeated = await service.get_invitation(owner, invitation.id)
    assert repeated.question_set == invitation.question_set


async def test_public_feedback_persists_the_intermediate_rating(store, monkeypatch):
    repo, owner, service, invitation, _ = await published(store)
    question_id = invitation.questions.default_question_id
    monkeypatch.setitem(
        app.dependency_overrides, require_authenticated, lambda: SimpleNamespace(id=owner)
    )
    monkeypatch.setitem(app.dependency_overrides, get_invitations, lambda: service)
    headers = {"Idempotency-Key": str(uuid4())}
    body = {"invitation_question_id": str(question_id), "value": "somewhat_helpful"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="https://test"
    ) as client:
        path = f"/exteriorization/invitations/{invitation.id}/feedback"
        result = await client.post(path, json=body, headers=headers)
        repeated = await client.post(path, json=body, headers=headers)

    assert result.status_code == repeated.status_code == 200
    assert result.json() == repeated.json()
    assert result.json()["value"] == "somewhat_helpful"
    stored = await rows(repo, InvitationFeedback, owner)
    assert [(item.question_id, item.value) for item in stored] == [
        (question_id, "somewhat_helpful")
    ]


async def test_concurrent_feedback_replays_once_and_closes_all_depths_of_topic(store):
    repo, owner, service, invitation, now = await published(store)
    question = invitation.questions.question_groups[0].questions[2]
    key = uuid4()
    first, second = await asyncio.gather(
        *[
            service.activity.feedback(owner, invitation.id, feedback(question), key)
            for _ in range(2)
        ]
    )
    assert first == second
    assert len(await rows(repo, InvitationFeedback, owner)) == 1
    async with repo.sessions() as session:
        closed = await session.scalar(
            select(InvitationTopic).where(
                InvitationTopic.user_id == owner,
                InvitationTopic.status == "closed",
            )
        )
        assert closed.last_feedback_sequence == 1
        closed_id = closed.id
    with pytest.raises(InvitationError, match="idempotency_conflict"):
        await service.activity.feedback(owner, invitation.id, feedback(question, "helpful"), key)
    await service.activity.feedback(owner, invitation.id, feedback(question, "helpful"), uuid4())
    async with repo.sessions() as session:
        topic = await session.get(InvitationTopic, closed_id)
        assert topic.status == "closed" and topic.last_feedback_sequence == 2
    tomorrow = now + timedelta(days=1)
    await due_now(repo, owner, tomorrow)
    assert await ScheduleInvitations(repo).execute(tomorrow) == 1
    async with repo.sessions() as session:
        latest = await session.scalar(
            select(Invitation).where(
                Invitation.user_id == owner,
                Invitation.local_date == tomorrow.date(),
            )
        )
        assert latest.candidate_id != invitation.candidate_id


async def test_interactions_deduplicate_observation_and_reject_changed_event_content(store):
    repo, owner, service, invitation, _ = await published(store)
    group = invitation.questions.question_groups[0]
    question = group.questions[1]
    event = shown(question)
    key = uuid4()
    first = await service.activity.interactions(owner, invitation.id, event, key)
    assert await service.activity.interactions(owner, invitation.id, event, key) == first
    await service.activity.interactions(owner, invitation.id, event, uuid4())
    assert len(await rows(repo, InvitationInteractionRecord, owner)) == 1
    async with repo.transaction() as tx:
        original = await tx.catalog_state(owner, catalog_topics(owner))
    await service.activity.interactions(owner, invitation.id, shown(question), uuid4())
    await service.activity.interactions(owner, invitation.id, shown(group.questions[2]), uuid4())
    async with repo.transaction() as tx:
        repeated = await tx.catalog_state(owner, catalog_topics(owner))
    assert original == repeated
    altered = shown(question, identifier=event.events[0].event_id, kind="passed")
    with pytest.raises(InvitationError, match="idempotency_conflict"):
        await service.activity.interactions(owner, invitation.id, altered, uuid4())
    assert len(await rows(repo, InvitationInteractionRecord, owner)) == 3


async def test_activity_http_validates_owner_origin_shape_and_replay(store, monkeypatch):
    repo, owner, service, invitation, _ = await published(store)
    question = invitation.questions.question_groups[0].questions[0]
    app.dependency_overrides[require_authenticated] = lambda: SimpleNamespace(id=owner)
    app.dependency_overrides[get_invitations] = lambda: service
    path = f"/exteriorization/invitations/{invitation.id}/feedback"
    payload = feedback(question).model_dump(mode="json")
    headers = {"Idempotency-Key": str(uuid4()), "Origin": "https://test"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="https://test"
    ) as client:
        first = await client.post(path, json=payload, headers=headers)
        assert first.status_code == 200
        assert (await client.post(path, json=payload, headers=headers)).json() == first.json()
        changed = await client.post(path, json={**payload, "value": "helpful"}, headers=headers)
        assert changed.status_code == 409
        assert (
            await client.post(path, json={**payload, "user_id": str(owner)}, headers=headers)
        ).status_code == 422
        assert (
            await client.post(path, json=payload, headers={**headers, "Origin": "https://evil"})
        ).status_code == 403
        assert (
            await client.post(
                path, json={**payload, "invitation_question_id": str(uuid4())}, headers=headers
            )
        ).status_code == 404
        app.dependency_overrides[require_authenticated] = lambda: SimpleNamespace(id=store[1][1])
        assert (await client.post(path, json=payload, headers=headers)).status_code == 404
        monkeypatch.setattr(
            "src.bootstrap.auth.get_settings",
            lambda: SimpleNamespace(
                auth_session_secret="synthetic-auth-test-secret",
                auth_session_ttl_seconds=3600,
            ),
        )
        monkeypatch.setattr("src.bootstrap.database.get_session_maker", lambda: repo.sessions)
        app.dependency_overrides.pop(require_authenticated)
        assert (await client.post(path, json=payload, headers=headers)).status_code == 401


async def test_all_topics_closed_omits_and_reserves_occurrence_without_relaxing_limits(store):
    repo, owner, _, invitation, now = await published(store)
    async with repo.sessions.begin() as session:
        await session.execute(
            update(InvitationTopic)
            .where(InvitationTopic.user_id == owner)
            .values(
                status="closed",
                restricted_at=now,
            )
        )
    tomorrow = now + timedelta(days=1)
    await due_now(repo, owner, tomorrow)
    assert await ScheduleInvitations(repo).execute(tomorrow) == 0
    occurrences = await rows(repo, InvitationOccurrence, owner)
    assert {item.outcome for item in occurrences} == {"published", "no_eligible_questions"}
    await due_now(repo, owner, tomorrow)
    assert await ScheduleInvitations(repo).execute(tomorrow) == 0
    assert len(await rows(repo, Invitation, owner)) == 1
    assert (await rows(repo, Invitation, owner))[0].id == invitation.id


async def test_restore_returns_catalog_topic_to_selection_after_its_normal_rest(store):
    repo, owner, service, invitation, now = await published(store)
    question_id = invitation.questions.default_question_id
    question = next(
        q
        for group in invitation.questions.question_groups
        for q in group.questions
        if q.id == question_id
    )
    await service.activity.interactions(owner, invitation.id, shown(question), uuid4())
    async with repo.transaction() as transaction:
        topic = await transaction.feedback_topic(owner, invitation.id, question_id)
    async with repo.sessions.begin() as session:
        await session.execute(
            update(InvitationTopic)
            .where(InvitationTopic.user_id == owner)
            .values(status="closed", restricted_at=now)
        )

    restricted = await service.get_invitation(owner, invitation.id)
    assert question_id not in restricted.available_question_ids
    current = next(item for item in await service.restricted_topics(owner) if item.id == topic.id)
    await service.activity.restore_topic(owner, current.id, current.revision, uuid4())

    restored = await service.get_invitation(owner, invitation.id)
    assert restored.question_set == invitation.question_set
    assert question_id in restored.available_question_ids
    scheduler = ScheduleInvitations(repo)
    during_rest = await due_now(repo, owner, now + timedelta(days=3))
    assert await scheduler.execute(during_rest) == 0
    after_rest = await due_now(repo, owner, now + timedelta(days=10))
    assert await scheduler.execute(after_rest) == 1
    invitations = await rows(repo, Invitation, owner)
    assert len(invitations) == 2
    new_invitation = next(item for item in invitations if item.id != invitation.id)
    assert new_invitation.candidate_id == invitation.candidate_id
    assert len(new_invitation.question_set["question_groups"]) == 1


async def test_test_invitation_activity_does_not_consume_real_topic_history(store):
    repo, owner, service, subscriptions = await setup(store, devices=1)
    invitation = await service.test(owner, "session-0", subscriptions[0].id, uuid4())
    question = invitation.questions.question_groups[0].questions[1]
    await service.activity.feedback(owner, invitation.id, feedback(question), uuid4())
    await service.activity.interactions(owner, invitation.id, shown(question), uuid4())
    async with repo.transaction() as tx:
        facts = await tx.catalog_state(owner, catalog_topics(owner))
    assert all(item.topic.status == "open" and item.last_shown_at is None for item in facts)
    assert await ScheduleInvitations(repo).execute(await due_now(repo, owner)) == 1
    invitation = next(row for row in await rows(repo, Invitation, owner) if row.kind == "scheduled")
    assert invitation.candidate_id == "daily_01"


async def test_legacy_activity_does_not_invent_topic_or_rewrite_historical_question(store):
    repo, owner, service, _ = await setup(store, devices=0)
    now = datetime.now(UTC)
    identifier = uuid4()
    async with repo.sessions.begin() as session:
        session.add(
            Invitation(
                id=identifier,
                user_id=owner,
                kind="test",
                local_date=now.date(),
                timezone="UTC",
                scheduled_at=now,
                expires_at=now + timedelta(hours=1),
                occurrence_key=str(uuid4()),
                source="generic",
                candidate_id="daily_01",
                category="registro",
                question="¿Cómo estuvo tu día?",
                engine_version="generic-v1",
                catalog_version="1",
                created_at=now,
            )
        )
    invitation = await service.get_invitation(owner, identifier)
    package = invitation.questions
    assert package.question_groups[0].layout == "legacy"
    question = package.question_groups[0].questions[0]
    await service.activity.feedback(owner, identifier, feedback(question), uuid4())
    async with repo.sessions() as session:
        row = await session.get(Invitation, identifier)
        assert row.question_set is None and row.question == "¿Cómo estuvo tu día?"
        assert (
            await session.scalar(
                select(func.count())
                .select_from(InvitationTopic)
                .where(
                    InvitationTopic.user_id == owner,
                )
            )
            == 0
        )


async def test_interaction_http_batch_rolls_back_when_a_later_event_conflicts(store):
    repo, owner, service, invitation, _ = await published(store)
    question = invitation.questions.question_groups[0].questions[1]
    event = shown(question)
    await service.activity.interactions(owner, invitation.id, event, uuid4())
    fresh = shown(question).events[0]
    changed = shown(question, identifier=event.events[0].event_id, kind="passed").events[0]
    batch = InvitationInteractions(events=(fresh, changed))
    app.dependency_overrides[require_authenticated] = lambda: SimpleNamespace(id=owner)
    app.dependency_overrides[get_invitations] = lambda: service
    path = f"/exteriorization/invitations/{invitation.id}/interactions"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="https://test"
    ) as client:
        result = await client.post(
            path, json=batch.model_dump(mode="json"), headers={"Idempotency-Key": str(uuid4())}
        )
        assert result.status_code == 409
        assert len(await rows(repo, InvitationInteractionRecord, owner)) == 1
        assert len(await rows(repo, InvitationActivityReceipt, owner)) == 1
        payload = {"events": [fresh.model_dump(mode="json")]}
        headers = {"Idempotency-Key": str(uuid4())}
        result = await client.post(path, json=payload, headers=headers)
        assert result.status_code == 200
        assert result.json()["recorded_event_ids"] == [str(fresh.event_id)]
        assert (await client.post(path, json=payload, headers=headers)).json() == result.json()
        invalid = {"events": [fresh.model_dump(mode="json"), fresh.model_dump(mode="json")]}
        assert (await client.post(path, json=invalid, headers=headers)).status_code == 422


async def test_feedback_uses_the_policy_frozen_when_invitation_was_created(store, monkeypatch):
    from src.core.exteriorization.question_policy import QuestionPolicy

    monkeypatch.setattr(
        "src.use_cases.exteriorization.generate_invitation.QuestionPolicy",
        lambda: QuestionPolicy(rest_days=2),
    )
    repo, owner, service, invitation, _ = await published(store)
    assert invitation.question_policy["rest_days"] == 2
    question = invitation.questions.question_groups[0].questions[1]
    receipt = await service.activity.feedback(
        owner, invitation.id, feedback(question, "not_now"), uuid4()
    )
    async with repo.sessions() as session:
        paused = await session.scalar(
            select(InvitationTopic).where(
                InvitationTopic.user_id == owner,
                InvitationTopic.status == "paused",
            )
        )
        assert paused.paused_until - datetime.fromisoformat(receipt["recorded_at"]) == timedelta(
            days=2
        )


async def test_explicit_pause_and_undo_replay_without_erasing_newer_restrictions(store):
    repo, owner, service, invitation, _ = await published(store)
    question = invitation.questions.question_groups[0].questions[1]
    key = uuid4()
    pause = await service.activity.pause_topic(owner, invitation.id, question.id, key)
    assert await service.activity.pause_topic(owner, invitation.id, question.id, key) == pause
    async with repo.sessions() as session:
        paused = await session.scalar(
            select(InvitationTopic).where(
                InvitationTopic.user_id == owner, InvitationTopic.status == "paused"
            )
        )
        assert paused is not None
    undo_key = uuid4()
    result = await service.activity.undo_topic_pause(
        owner, invitation.id, UUID(pause["id"]), undo_key
    )
    assert (
        await service.activity.undo_topic_pause(owner, invitation.id, UUID(pause["id"]), undo_key)
        == result
    )
    pause = await service.activity.pause_topic(owner, invitation.id, question.id, uuid4())
    await service.activity.feedback(owner, invitation.id, feedback(question, "closed"), uuid4())
    with pytest.raises(InvitationError, match="topic_pause_superseded"):
        await service.activity.undo_topic_pause(owner, invitation.id, UUID(pause["id"]), uuid4())
    async with repo.sessions() as session:
        closed = await session.scalar(
            select(InvitationTopic).where(
                InvitationTopic.user_id == owner, InvitationTopic.status == "closed"
            )
        )
        assert closed is not None
