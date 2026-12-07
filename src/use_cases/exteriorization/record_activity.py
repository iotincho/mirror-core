"""Record invitation activity and explicit topic decisions atomically."""

from uuid import UUID, uuid4

from src.core.exteriorization.models import InvitationError
from src.core.exteriorization.question_contracts import (
    InvitationResponseReference,
    resolve_response_question,
)
from src.core.exteriorization.question_policy import (
    QuestionPolicy,
    TopicFeedback,
    TopicState,
    apply_topic_feedback,
)
from src.core.processing.submissions import fingerprint


class RecordInvitationActivity:
    def __init__(self, repository):
        self.repository = repository

    @staticmethod
    def check_question(invitation, question_id):
        try:
            resolve_response_question(
                invitation.questions,
                InvitationResponseReference(
                    invitation_id=invitation.id,
                    invitation_question_id=question_id,
                ),
            )
        except ValueError:
            raise InvitationError("invitation_question_not_found") from None

    async def feedback(self, owner, invitation_id, choice, key):
        request_hash = fingerprint(
            {
                "invitation_id": str(invitation_id),
                **choice.model_dump(mode="json"),
            }
        )
        async with self.repository.transaction() as transaction:
            # Same lock order as generation: owner preference, invitation, topic.
            await transaction.preference(owner)
            invitation = await transaction.invitation(owner, invitation_id)
            self.check_question(invitation, choice.invitation_question_id)
            previous = await transaction.activity_receipt(owner, "feedback", key, request_hash)
            if previous is not None:
                return previous
            now = await transaction.now()
            topic = await transaction.feedback_topic(
                owner, invitation_id, choice.invitation_question_id
            )
            sequence = None
            if topic is not None and invitation.kind == "scheduled":
                sequence = topic.last_feedback_sequence + 1
                updated = apply_topic_feedback(
                    topic,
                    TopicFeedback(
                        user_id=owner,
                        topic_id=topic.id,
                        value=choice.value,
                        sequence=sequence,
                        received_at=now,
                    ),
                    QuestionPolicy.model_validate(invitation.question_policy)
                    if invitation.question_policy
                    else QuestionPolicy(),
                )
                await transaction.save_topic(updated)
            identifier = uuid4()
            body = dict(
                id=str(identifier),
                invitation_id=str(invitation_id),
                invitation_question_id=str(choice.invitation_question_id),
                value=choice.value,
                recorded_at=now.isoformat(),
            )
            await transaction.save_activity_receipt(
                owner,
                "feedback",
                key,
                request_hash,
                body,
                identifier,
            )
            await transaction.append_feedback(
                owner,
                invitation_id,
                choice.invitation_question_id,
                choice.value,
                now,
                identifier,
                sequence,
            )
            return body

    async def pause_topic(self, owner, invitation_id, question_id, key):
        request_hash = fingerprint(
            {"invitation_id": str(invitation_id), "invitation_question_id": str(question_id)}
        )
        async with self.repository.transaction() as transaction:
            await transaction.preference(owner)
            invitation = await transaction.invitation(owner, invitation_id)
            self.check_question(invitation, question_id)
            previous = await transaction.activity_receipt(owner, "pause_topic", key, request_hash)
            if previous is not None:
                return previous
            topic = await transaction.feedback_topic(owner, invitation_id, question_id)
            if topic is None or invitation.kind != "scheduled":
                raise InvitationError("invitation_topic_unavailable")
            if topic.status in {"closed", "do_not_prompt"}:
                raise InvitationError("invitation_topic_restricted")
            now = await transaction.now()
            sequence = topic.last_feedback_sequence + 1
            updated = apply_topic_feedback(
                topic,
                TopicFeedback(
                    user_id=owner,
                    topic_id=topic.id,
                    value="not_now",
                    sequence=sequence,
                    received_at=now,
                ),
                QuestionPolicy.model_validate(invitation.question_policy)
                if invitation.question_policy
                else QuestionPolicy(),
            )
            identifier = uuid4()
            body = {
                "id": str(identifier),
                "invitation_id": str(invitation_id),
                "invitation_question_id": str(question_id),
                "paused_until": updated.paused_until.isoformat(),
                # Stored in the owner-scoped receipt, not exposed by the response schema.
                "previous_topic": topic.model_dump(mode="json"),
                "applied_sequence": sequence,
            }
            await transaction.save_topic(updated)
            await transaction.save_activity_receipt(
                owner, "pause_topic", key, request_hash, body, identifier
            )
            await transaction.append_feedback(
                owner, invitation_id, question_id, "not_now", now, identifier, sequence
            )
            return body

    async def undo_topic_pause(self, owner, invitation_id, pause_id, key):
        request_hash = fingerprint({"invitation_id": str(invitation_id), "pause_id": str(pause_id)})
        async with self.repository.transaction() as transaction:
            await transaction.preference(owner)
            await transaction.invitation(owner, invitation_id)
            previous = await transaction.activity_receipt(
                owner, "undo_topic_pause", key, request_hash
            )
            if previous is not None:
                return previous
            pause = await transaction.activity_receipt_by_id(owner, "pause_topic", pause_id)
            if pause is None or pause["invitation_id"] != str(invitation_id):
                raise InvitationError("topic_pause_not_found")
            question_id = UUID(pause["invitation_question_id"])
            topic = await transaction.feedback_topic(owner, invitation_id, question_id)
            before = TopicState.model_validate(pause["previous_topic"])
            if (
                topic is None
                or topic.id != before.id
                or before.user_id != owner
                or topic.status != "paused"
                or topic.last_feedback_sequence != pause["applied_sequence"]
            ):
                raise InvitationError("topic_pause_superseded")
            restored = before.model_copy(
                update={"last_feedback_sequence": topic.last_feedback_sequence + 1}
            )
            await transaction.save_topic(restored)
            body = {"pause_id": str(pause_id), "invitation_id": str(invitation_id)}
            await transaction.save_activity_receipt(
                owner, "undo_topic_pause", key, request_hash, body, uuid4()
            )
            return body

    async def restore_topic(self, owner: UUID, topic_id: UUID, revision: str, key: UUID):
        request_hash = fingerprint({"topic_id": str(topic_id), "revision": revision})
        async with self.repository.transaction() as transaction:
            await transaction.preference(owner)
            previous = await transaction.activity_receipt(owner, "restore_topic", key, request_hash)
            if previous is not None:
                return previous
            topic = await transaction.topic_for_update(owner, topic_id)
            if topic is None:
                raise InvitationError("invitation_topic_not_found")
            now = await transaction.now()
            if (
                topic.restriction_revision() != revision
                or topic.status == "open"
                or (topic.paused_until is not None and topic.paused_until <= now)
            ):
                raise InvitationError("topic_restriction_changed")

            restored = topic.model_copy(
                update={
                    "status": "open",
                    "restricted_at": None,
                    "paused_until": None,
                    "last_feedback_sequence": topic.last_feedback_sequence + 1,
                }
            )
            restore_id = uuid4()
            body = {
                "id": str(restored.id),
                "restore_id": str(restore_id),
                "status": restored.status,
                "revision": restored.restriction_revision(),
                "restored_at": now.isoformat(),
                "previous_status": topic.status,
                "previous_restricted_at": topic.restricted_at.isoformat(),
                "previous_paused_until": topic.paused_until.isoformat()
                if topic.paused_until
                else None,
            }
            await transaction.save_topic(restored)
            await transaction.save_activity_receipt(
                owner, "restore_topic", key, request_hash, body, restore_id
            )
            return body

    async def undo_topic_restore(self, owner: UUID, topic_id: UUID, restore_id: UUID, key: UUID):
        request_hash = fingerprint({"topic_id": str(topic_id), "restore_id": str(restore_id)})
        async with self.repository.transaction() as transaction:
            await transaction.preference(owner)
            previous = await transaction.activity_receipt(
                owner, "undo_topic_restore", key, request_hash
            )
            if previous is not None:
                return previous
            restore = await transaction.activity_receipt_by_id(owner, "restore_topic", restore_id)
            if restore is None or restore["id"] != str(topic_id):
                raise InvitationError("topic_restore_not_found")
            topic = await transaction.topic_for_update(owner, topic_id)
            if topic is None or topic.restriction_revision() != restore["revision"]:
                raise InvitationError("topic_restriction_changed")

            restricted = TopicState.model_validate(
                {
                    **topic.model_dump(),
                    "status": restore["previous_status"],
                    "restricted_at": restore["previous_restricted_at"],
                    "paused_until": restore["previous_paused_until"],
                    "last_feedback_sequence": topic.last_feedback_sequence + 1,
                }
            )
            if (
                restricted.paused_until is not None
                and restricted.paused_until <= await transaction.now()
            ):
                raise InvitationError("topic_restriction_changed")
            body = {
                "id": str(topic_id),
                "status": restricted.status,
                "revision": restricted.restriction_revision(),
            }
            await transaction.save_topic(restricted)
            await transaction.save_activity_receipt(
                owner, "undo_topic_restore", key, request_hash, body, uuid4()
            )
            return body

    async def interactions(self, owner, invitation_id, batch, key):
        request_hash = fingerprint(
            {
                "invitation_id": str(invitation_id),
                **batch.model_dump(mode="json"),
            }
        )
        async with self.repository.transaction() as transaction:
            await transaction.preference(owner)
            invitation = await transaction.invitation(owner, invitation_id)
            events = tuple(
                event
                if event.invitation_question_id is not None
                else event.model_copy(
                    update={"invitation_question_id": invitation.default_question_id}
                )
                for event in batch.events
            )
            for event in events:
                self.check_question(invitation, event.invitation_question_id)
            previous = await transaction.activity_receipt(owner, "interactions", key, request_hash)
            if previous is not None:
                return previous
            await transaction.record_interactions(
                owner, invitation_id, events, await transaction.now()
            )
            body = {"recorded_event_ids": [str(event.event_id) for event in batch.events]}
            await transaction.save_activity_receipt(
                owner,
                "interactions",
                key,
                request_hash,
                body,
                uuid4(),
            )
            return body
