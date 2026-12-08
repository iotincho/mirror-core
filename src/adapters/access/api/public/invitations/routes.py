"""Public invitation routes; translate requests to owner-scoped application actions."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response

from src.adapters.access.api.public.auth.cookies import COOKIE_NAME
from src.adapters.access.api.public.invitations.schemas import (
    FeedbackInput,
    FeedbackRead,
    InteractionsRead,
    InvitationRead,
    PendingInvitationRead,
    PreferenceRead,
    PreferenceUpdate,
    SubscriptionCreate,
    SubscriptionRead,
    TestInvitationRequest,
    TopicPauseInput,
    TopicPauseRead,
    TopicPauseUndoRead,
    TopicRestoreInput,
    TopicRestoreRead,
    TopicRestoreUndoRead,
)
from src.core.auth.identity import AuthenticatedUser
from src.core.exteriorization.models import (
    Invitation,
    InvitationPreference,
    PushSubscription,
    session_fingerprint,
)
from src.core.exteriorization.question_contracts import (
    InvitationFeedbackChoice,
    InvitationInteractions,
)
from src.core.exteriorization.question_policy import RestrictedTopic
from src.use_cases.exteriorization.configure_invitations import ConfigureInvitations


def fingerprint(request: Request) -> str:
    token = request.cookies.get(COOKIE_NAME)
    if not token:
        raise HTTPException(401, "Authentication required")
    return session_fingerprint(token)


def build_router(
    get_authenticated_user, get_invitations, require_same_origin, get_journal_queries=None
):
    router = APIRouter(
        prefix="/exteriorization",
        tags=["exteriorization"],
        dependencies=[Depends(require_same_origin)],
    )
    User = Annotated[AuthenticatedUser, Depends(get_authenticated_user)]
    Service = Annotated[ConfigureInvitations, Depends(get_invitations)]

    async def enrich(value, owner, queries):
        if queries is None:
            return value
        from src.adapters.access.api.public.routes.journals import invoke

        context = await invoke(queries.invitation_context(owner, value.id))
        return {**InvitationRead.model_validate(value).model_dump(), "journal_context": context}

    def absent_queries():
        return None

    Journals = Annotated[object, Depends(get_journal_queries or absent_queries)]

    @router.get("/preferences", response_model=PreferenceRead)
    async def preferences(user: User, service: Service) -> InvitationPreference:
        return await service.preferences(user.id)

    @router.get("/topics/restricted", response_model=list[RestrictedTopic])
    async def restricted_topics(user: User, service: Service, response: Response):
        response.headers["Cache-Control"] = "no-store"
        return await service.restricted_topics(user.id)

    @router.post("/topics/{topic_id}/restore", response_model=TopicRestoreRead)
    async def restore_topic(
        topic_id: UUID,
        payload: TopicRestoreInput,
        user: User,
        service: Service,
        key: Annotated[UUID, Header(alias="Idempotency-Key")],
    ):
        return await service.activity.restore_topic(user.id, topic_id, payload.revision, key)

    @router.post(
        "/topics/{topic_id}/restore/{restore_id}/undo",
        response_model=TopicRestoreUndoRead,
    )
    async def undo_topic_restore(
        topic_id: UUID,
        restore_id: UUID,
        user: User,
        service: Service,
        key: Annotated[UUID, Header(alias="Idempotency-Key")],
    ):
        return await service.activity.undo_topic_restore(user.id, topic_id, restore_id, key)

    @router.put("/preferences", response_model=PreferenceRead)
    async def configure(
        payload: PreferenceUpdate,
        user: User,
        service: Service,
    ) -> InvitationPreference:
        return await service.configure(
            user.id, payload.enabled, payload.local_time, payload.timezone, payload.weekdays
        )

    @router.get("/push/public-key")
    async def public_key(user: User, service: Service) -> dict[str, str]:
        return {"public_key": service.public_key()}

    @router.post("/push/subscriptions", response_model=SubscriptionRead)
    async def subscribe(
        payload: SubscriptionCreate,
        request: Request,
        user: User,
        service: Service,
    ) -> PushSubscription:
        service.validate_push_subscription(
            payload.endpoint,
            payload.keys.p256dh,
            payload.keys.auth,
        )
        return await service.subscribe(
            user.id,
            fingerprint(request),
            payload.endpoint,
            payload.keys.p256dh,
            payload.keys.auth,
        )

    @router.delete("/push/subscriptions/{subscription_id}", status_code=204)
    async def unsubscribe(
        subscription_id: UUID,
        request: Request,
        user: User,
        service: Service,
    ) -> None:
        await service.unsubscribe(user.id, fingerprint(request), subscription_id)

    @router.post("/invitations/test", response_model=InvitationRead, status_code=202)
    async def test_invitation(
        payload: TestInvitationRequest,
        request: Request,
        user: User,
        service: Service,
        key: Annotated[UUID, Header(alias="Idempotency-Key")],
    ) -> Invitation:
        service.public_key()
        return await service.test(user.id, fingerprint(request), payload.subscription_id, key)

    @router.get("/invitations/pending", response_model=PendingInvitationRead | None)
    async def pending_invitation(user: User, service: Service, response: Response):
        response.headers["Cache-Control"] = "no-store"
        return await service.pending_invitation(user.id)

    @router.get("/invitations/{invitation_id}", response_model=InvitationRead)
    async def invitation(invitation_id: UUID, user: User, service: Service, queries: Journals):
        return await enrich(await service.get_invitation(user.id, invitation_id), user.id, queries)

    @router.post("/invitations/{invitation_id}/opened", response_model=InvitationRead)
    async def opened(invitation_id: UUID, user: User, service: Service, queries: Journals):
        return await enrich(await service.open_invitation(user.id, invitation_id), user.id, queries)

    @router.post("/invitations/{invitation_id}/feedback", response_model=FeedbackRead)
    async def feedback(
        invitation_id: UUID,
        payload: FeedbackInput,
        user: User,
        service: Service,
        key: Annotated[UUID, Header(alias="Idempotency-Key")],
    ):
        return await service.activity.feedback(
            user.id,
            invitation_id,
            InvitationFeedbackChoice(**payload.model_dump()),
            key,
        )

    @router.post("/invitations/{invitation_id}/interactions", response_model=InteractionsRead)
    async def interactions(
        invitation_id: UUID,
        payload: InvitationInteractions,
        user: User,
        service: Service,
        key: Annotated[UUID, Header(alias="Idempotency-Key")],
    ):
        return await service.activity.interactions(
            user.id,
            invitation_id,
            payload,
            key,
        )

    @router.post("/invitations/{invitation_id}/topic-pause", response_model=TopicPauseRead)
    async def pause_topic(
        invitation_id: UUID,
        payload: TopicPauseInput,
        user: User,
        service: Service,
        key: Annotated[UUID, Header(alias="Idempotency-Key")],
    ):
        return await service.activity.pause_topic(
            user.id, invitation_id, payload.invitation_question_id, key
        )

    @router.post(
        "/invitations/{invitation_id}/topic-pause/{pause_id}/undo",
        response_model=TopicPauseUndoRead,
    )
    async def undo_topic_pause(
        invitation_id: UUID,
        pause_id: UUID,
        user: User,
        service: Service,
        key: Annotated[UUID, Header(alias="Idempotency-Key")],
    ):
        return await service.activity.undo_topic_pause(user.id, invitation_id, pause_id, key)

    return router
