"""Pure engine/time tests and Web Push adapter contract checks."""

import base64
from datetime import UTC, date, datetime
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ec import SECP256R1, generate_private_key
from pydantic import ValidationError

from src.adapters.access.api.public.invitations.schemas import PreferenceUpdate
from src.adapters.providers.web_push.configuration import validate_subscription
from src.bootstrap.invitations import WebPushTransport
from src.bootstrap.settings import Settings
from src.core.exteriorization.catalog import CATALOG
from src.core.exteriorization.contracts import EngineContext
from src.core.exteriorization.engine import select_trigger
from src.core.exteriorization.models import InvitationError
from src.core.exteriorization.scheduling import (
    generation_cutoff,
    next_occurrence,
    scheduled_at,
    scheduled_expiry,
)


@pytest.fixture
def anyio_backend():
    return "asyncio"


def test_catalog_and_rotation_have_stable_general_questions():
    assert len(CATALOG) == len({item.candidate_id for item in CATALOG}) == 12
    now = datetime(2026, 10, 13, tzinfo=UTC)
    context = EngineContext(now, "UTC")
    assert select_trigger(context).candidate_id == "daily_01"
    history = ()
    for _ in range(40):
        trigger = select_trigger(EngineContext(now, "UTC", history), choose=lambda items: items[0])
        assert trigger.candidate_id not in {item.candidate_id for item in history[:7]}
        if history:
            assert trigger.category != history[0].category
        history = (trigger,) + history


def test_filters_relax_without_preventing_selection():
    context = EngineContext(datetime.now(UTC), "UTC", (CATALOG[0],))
    assert select_trigger(context, catalog=(CATALOG[0],)) == CATALOG[0]
    assert select_trigger(context, catalog=CATALOG[:2]).candidate_id == "daily_02"


def test_local_time_and_date_boundary():
    due = scheduled_at(date(2026, 10, 13), "20:30", "America/Argentina/Buenos_Aires")
    assert due == datetime(2026, 10, 13, 23, 30, tzinfo=UTC)
    assert next_occurrence(due, "20:30", "America/Argentina/Buenos_Aires").day == 14
    assert generation_cutoff(due, "America/Argentina/Buenos_Aires") == datetime(
        2026,
        10,
        14,
        1,
        30,
        tzinfo=UTC,
    )
    late = scheduled_at(date(2026, 10, 13), "23:30", "America/Argentina/Buenos_Aires")
    assert generation_cutoff(late, "America/Argentina/Buenos_Aires") == datetime(
        2026,
        10,
        14,
        3,
        tzinfo=UTC,
    )
    assert scheduled_expiry(late) == scheduled_at(
        date(2026, 10, 14), "23:30", "America/Argentina/Buenos_Aires"
    )


def test_scheduled_expiry_is_24_elapsed_hours_across_a_clock_change():
    zone = "America/New_York"
    due = scheduled_at(date(2026, 3, 7), "23:30", zone)
    assert scheduled_expiry(due) == scheduled_at(date(2026, 3, 9), "00:30", zone)


def test_dst_gap_uses_first_valid_minute_and_fold_uses_first_occurrence():
    assert scheduled_at(date(2026, 3, 8), "02:30", "America/New_York") == datetime(
        2026,
        3,
        8,
        7,
        tzinfo=UTC,
    )
    assert scheduled_at(date(2026, 11, 1), "01:30", "America/New_York") == datetime(
        2026,
        11,
        1,
        5,
        30,
        tzinfo=UTC,
    )
    assert next_occurrence(datetime(2026, 11, 1, 6, tzinfo=UTC), "01:30", "America/New_York") == (
        datetime(2026, 11, 2, 6, 30, tzinfo=UTC)
    )


def test_weekly_occurrences_use_local_weekdays_and_skip_unselected_days():
    weekdays = [1, 3, 5]
    assert next_occurrence(
        datetime(2026, 11, 9, 11, tzinfo=UTC), "09:00", "America/Argentina/Buenos_Aires", weekdays
    ) == datetime(2026, 11, 9, 12, tzinfo=UTC)
    assert next_occurrence(
        datetime(2026, 11, 9, 12, tzinfo=UTC), "09:00", "America/Argentina/Buenos_Aires", weekdays
    ) == datetime(2026, 11, 11, 12, tzinfo=UTC)
    assert next_occurrence(datetime(2026, 11, 13, 13, tzinfo=UTC), "09:00", "UTC", weekdays) == (
        datetime(2026, 11, 16, 9, tzinfo=UTC)
    )


def test_weekly_schedule_keeps_dst_policy_and_skips_a_missing_calendar_date():
    assert next_occurrence(
        datetime(2026, 3, 7, 18, tzinfo=UTC), "02:30", "America/New_York", [7]
    ) == datetime(2026, 3, 8, 7, tzinfo=UTC)
    assert next_occurrence(
        datetime(2011, 12, 29, 12, tzinfo=UTC), "09:00", "Pacific/Apia", [5]
    ) == datetime(2012, 1, 5, 19, tzinfo=UTC)


@pytest.mark.parametrize("days", [[], [0], [8], [1, 1], [True], ["1"], [1] * 8])
def test_configuration_rejects_invalid_weekdays(days):
    with pytest.raises(ValidationError):
        PreferenceUpdate(enabled=True, timezone="UTC", weekdays=days)


def test_configuration_sorts_weekdays_and_omission_is_distinct_from_every_day():
    assert PreferenceUpdate(enabled=True, timezone="UTC", weekdays=[7, 1, 3]).weekdays == [1, 3, 7]
    assert PreferenceUpdate(enabled=True, timezone="UTC").weekdays is None


@pytest.mark.parametrize(
    "time,zone", [("24:30", "UTC"), ("1:00", "UTC"), ("20:30", "missing/zone")]
)
def test_configuration_rejects_invalid_times_and_zones(time, zone):
    with pytest.raises(ValidationError):
        PreferenceUpdate(enabled=True, local_time=time, timezone=zone)


def push_keys():
    public = (
        generate_private_key(SECP256R1())
        .public_key()
        .public_bytes(
            serialization.Encoding.X962,
            serialization.PublicFormat.UncompressedPoint,
        )
    )

    def encode(value):
        return base64.urlsafe_b64encode(value).decode().rstrip("=")

    return encode(public), encode(b"a" * 16)


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://fcm.googleapis.com/x",
        "https://127.0.0.1/x",
        "https://fcm.googleapis.com.evil.test/x",
        "https://user@fcm.googleapis.com/x",
    ],
)
def test_subscription_validation_rejects_arbitrary_destinations(endpoint):
    with pytest.raises(InvitationError):
        validate_subscription(endpoint, *push_keys(), ["fcm.googleapis.com"])


def test_valid_subscription_and_key_validation():
    endpoint = "https://fcm.googleapis.com/opaque-endpoint"
    validate_subscription(endpoint, *push_keys(), ["fcm.googleapis.com"])
    with pytest.raises(InvitationError):
        validate_subscription(endpoint, "invalid", "invalid", ["fcm.googleapis.com"])


@pytest.mark.anyio
@pytest.mark.parametrize(
    "status,retryable,expired",
    [
        (410, False, True),
        (404, False, True),
        (429, True, False),
        (503, True, False),
        (403, False, False),
    ],
)
async def test_transport_sanitizes_provider_failures(monkeypatch, status, retryable, expired):
    pywebpush = pytest.importorskip("pywebpush")

    def fail(**kwargs):
        raise pywebpush.WebPushException(
            "SECRET_ENDPOINT_PRIVATE_KEY",
            response=SimpleNamespace(status_code=status),
        )

    monkeypatch.setattr(pywebpush, "webpush", fail)
    transport = WebPushTransport(
        Settings(
            _env_file=None,
            WEB_PUSH_PRIVATE_KEY="private",
            WEB_PUSH_SUBJECT="mailto:test@example.com",
        )
    )
    result = await transport.send({}, {}, 60)
    assert (result.retryable, result.expired) == (retryable, expired)
    assert "SECRET" not in str(result)


@pytest.mark.anyio
async def test_real_webpush_encryption_and_vapid_with_http_boundary_simulated(
    tmp_path, monkeypatch
):
    pytest.importorskip("pywebpush")
    from requests import Response, Session

    from src.bootstrap.vapid import generate_keys

    private, public = generate_keys(tmp_path / "vapid")
    assert private.stat().st_mode & 0o777 == 0o600
    with pytest.raises(FileExistsError):
        generate_keys(tmp_path / "vapid")
    captures = []

    def accept(self, url, **kwargs):
        captures.append((url, kwargs))
        response = Response()
        response.status_code = 201
        return response

    monkeypatch.setattr(Session, "post", accept)
    p256dh, auth = push_keys()
    transport = WebPushTransport(
        Settings(
            _env_file=None,
            WEB_PUSH_PRIVATE_KEY=str(private),
            WEB_PUSH_PUBLIC_KEY=public.read_text().strip(),
            WEB_PUSH_SUBJECT="mailto:admin@example.com",
        )
    )
    result = await transport.send(
        {"endpoint": "https://fcm.googleapis.com/test", "keys": {"p256dh": p256dh, "auth": auth}},
        {"question": "Private invitation question"},
        57,
    )
    assert result.accepted and len(captures) == 1
    options = captures[0][1]
    assert b"Private invitation question" not in options["data"]
    assert options["headers"]["ttl"] == "57"
    assert "vapid" in options["headers"]["authorization"].lower()
    assert options["allow_redirects"] is False
