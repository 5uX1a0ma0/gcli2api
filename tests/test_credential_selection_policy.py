"""Selection budget, affinity, and structured OAuth credential actions."""

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import httpx
import pytest

import config
from src import credential_manager as manager, google_oauth_api as oauth, session_cache
from src.api import antigravity
from src.storage.database import Database
from src.upstream_errors import ErrorPolicy, UpstreamFailure


API_URL = "https://selection-policy.test"
MODEL = "claude-sonnet-4-6"


@pytest.fixture
async def db(tmp_path, monkeypatch):
    monkeypatch.delenv("POSTGRESQL_URI", raising=False)
    monkeypatch.setenv("CREDENTIALS_DIR", str(tmp_path))
    database = Database()
    await database.initialize()
    monkeypatch.setattr(manager, "get_database", AsyncMock(return_value=database))
    monkeypatch.setattr(manager, "get_credential_select_mode", AsyncMock(return_value="random"))
    monkeypatch.setattr(manager.random, "shuffle", lambda rows: None)
    try:
        yield database
    finally:
        await database.close()


async def store(db, email, models=None):
    data = {
        "access_token": email,
        "refresh_token": "refresh",
        "project_id": "project",
        "expiry": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
    }
    await db.store_credential(email, data)
    if models is not None:
        await save_models(db, email, models)
    return data


async def save_models(db, email, models):
    snapshot = await db.get_credential_models_info(email, API_URL)
    assert await db.save_credential_models(email, snapshot, models)


async def test_known_support_precedes_unknown_affinity_and_exclusion_preserves_binding(db, monkeypatch):
    unknown, first, second = "unknown@test", "first@test", "second@test"
    await store(db, unknown)
    await store(db, first, [MODEL])
    await store(db, second, [MODEL])
    bound = AsyncMock(return_value=unknown)
    set_binding = AsyncMock()
    probe = AsyncMock()
    monkeypatch.setattr(manager, "get_credential_select_mode", AsyncMock(return_value="cache"))
    monkeypatch.setattr(session_cache, "get_session_binding", bound)
    monkeypatch.setattr(session_cache, "set_session_binding", set_binding)
    monkeypatch.setattr(antigravity, "refresh_credential_models", probe)
    scan = AsyncMock(wraps=db.get_model_candidate_snapshot)
    monkeypatch.setattr(db, "get_model_candidate_snapshot", scan)

    selection = manager.CredentialSelection(MODEL, API_URL)
    assert (await manager.get_valid_credential(session_key="session", selection=selection))[0] == first
    set_binding.assert_awaited_once_with("session", first)
    bound.return_value = first
    assert (await manager.get_valid_credential(
        session_key="session", selection=selection, excluded_emails={first},
    ))[0] == second
    assert set_binding.await_count == 1
    await db.update_credential_state(first, {"disabled": True})
    assert await manager.get_valid_credential(
        selection=selection, preferred_email=first, only_preferred=True,
    ) is None
    assert scan.await_count == 1
    probe.assert_not_awaited()


async def test_unknown_candidates_need_positive_result_and_share_two_probe_limit(db, monkeypatch):
    first, second, third = "first@test", "second@test", "third@test"
    for email in (first, second, third):
        await store(db, email)
    calls = []

    async def discover(email, data, **kwargs):
        calls.append(email)
        if email != first:
            await save_models(db, email, [MODEL])
            return [MODEL]
        return None

    monkeypatch.setattr(antigravity, "refresh_credential_models", discover)
    selection = manager.CredentialSelection(MODEL, API_URL)
    assert (await manager.get_valid_credential(selection=selection))[0] == second
    assert await manager.get_valid_credential(selection=selection, excluded_emails={second}) is None
    assert calls == [first, second]


async def test_unknown_candidates_share_a_wall_clock_deadline(db, monkeypatch):
    await store(db, "first@test")
    await store(db, "second@test")
    calls = []

    async def blocked(email, data, **kwargs):
        calls.append(email)
        await asyncio.Event().wait()

    monkeypatch.setattr(antigravity, "refresh_credential_models", blocked)
    monkeypatch.setattr(manager, "MODEL_PROBE_TIMEOUT", 0.02)
    selection = manager.CredentialSelection(MODEL, API_URL)
    async with asyncio.timeout(1):
        assert await manager.get_valid_credential(selection=selection) is None
    assert calls == ["first@test"]


@pytest.mark.parametrize("action", ["return", "switch", "disable", "disable_and_switch", "retry"])
async def test_custom_discovery_terminal_policy_controls_candidate_fallback(db, monkeypatch, action):
    first, second = "first@test", "second@test"
    await store(db, first)
    await store(db, second)
    calls = []
    failure = UpstreamFailure(503)
    policy = ErrorPolicy(({"stage": "discovery", "status": 503, "action": action},), True)

    async def discover(email, data, *, probe_deadline, on_failure, **kwargs):
        assert probe_deadline == selection.probe_deadline
        calls.append(email)
        if email == first:
            # Model discovery may leave a previously verified result available in backoff.
            await save_models(db, first, [MODEL])
            on_failure(failure, policy.matched_action("discovery", failure))
            return None
        await save_models(db, email, [MODEL])
        return [MODEL]

    monkeypatch.setattr(antigravity, "refresh_credential_models", discover)
    selection = manager.CredentialSelection(MODEL, API_URL, policy=policy)
    result = await manager.get_valid_credential(selection=selection)
    if action in {"switch", "disable_and_switch"}:
        assert result[0] == second
        assert calls == [first, second]
        assert selection.terminal_failure is None
    else:
        assert result is None
        assert calls == [first]
        assert selection.terminal_discovery_failure is failure


async def expire(db, email):
    data = await store(db, email)
    data.update(refresh_token=email, expiry=(datetime.now(timezone.utc) - timedelta(hours=1)).isoformat())
    await db.store_credential(email, data)


@pytest.mark.parametrize(("action", "retry_after", "calls", "next_email", "disabled"), [
    ("return", None, ["first@test"], None, False),
    ("disable", None, ["first@test"], None, True),
    ("switch", None, ["first@test", "second@test"], "second@test", False),
    ("disable_and_switch", None, ["first@test", "second@test"], "second@test", True),
    ("retry", None, ["first@test", "first@test"], None, False),
    ("retry", "60", ["first@test"], None, False),
])
async def test_custom_oauth_actions_and_shared_retry_deadline(
    db, monkeypatch, action, retry_after, calls, next_email, disabled,
):
    first, second = "first@test", "second@test"
    await expire(db, first)
    await expire(db, second)
    requests = []

    async def post(_url, data, **kwargs):
        requests.append(data["refresh_token"])
        if data["refresh_token"] == first:
            headers = {"Retry-After": retry_after} if retry_after else {}
            return httpx.Response(503, json={"error": "temporarily_unavailable"}, headers=headers)
        return httpx.Response(200, json={"access_token": "fresh", "expires_in": 3600})

    monkeypatch.setattr(oauth, "post_async", post)
    monkeypatch.setattr(oauth, "get_oauth_proxy_url", AsyncMock(return_value=API_URL))
    monkeypatch.setattr(manager, "get_retry_429_enabled", AsyncMock(return_value=True))
    monkeypatch.setattr(manager, "get_retry_429_max_retries", AsyncMock(return_value=1))
    monkeypatch.setattr(manager, "get_retry_429_interval", AsyncMock(return_value=0.0))
    policy = ErrorPolicy(({"stage": "oauth", "status": 503, "action": action},), True)
    selection = manager.CredentialSelection(None, API_URL, policy=policy)
    async with asyncio.timeout(1):
        selected = await manager.get_valid_credential(selection=selection)
    assert (selected[0] if selected else None) == next_email
    assert requests == calls
    assert (await db.get_credential_state(first))["disabled"] is disabled
    if next_email is None:
        assert selection.terminal_oauth_failure.status == 503
        assert selection.terminal_oauth_failure.reason == "temporarily_unavailable"
    else:
        assert selection.terminal_failure is None


async def test_oauth_retry_success_clears_failure_and_persists_rotated_token(db, monkeypatch):
    email = "oauth@test"
    await expire(db, email)
    post = AsyncMock(side_effect=[
        httpx.Response(503, json={"error": "temporarily_unavailable"}),
        httpx.Response(200, json={"access_token": "fresh", "refresh_token": "rotated", "expires_in": 3600}),
    ])
    monkeypatch.setattr(oauth, "post_async", post)
    monkeypatch.setattr(oauth, "get_oauth_proxy_url", AsyncMock(return_value=API_URL))
    monkeypatch.setattr(manager, "get_retry_429_enabled", AsyncMock(return_value=True))
    monkeypatch.setattr(manager, "get_retry_429_max_retries", AsyncMock(return_value=1))
    monkeypatch.setattr(manager, "get_retry_429_interval", AsyncMock(return_value=0.0))
    policy = ErrorPolicy(({"stage": "oauth", "status": 503, "action": "retry"},), True)
    selection = manager.CredentialSelection(None, API_URL, policy=policy)
    selected, data = await manager.get_valid_credential(selection=selection)
    assert selected == email
    assert data["access_token"] == "fresh"
    assert (await db.get_credential(email))["refresh_token"] == "rotated"
    assert selection.terminal_failure is None
    assert post.await_count == 2


@pytest.mark.parametrize(("status", "body", "auto_ban", "disabled"), [
    (400, b'{"error":"invalid_grant"}', True, True),
    (400, b'{"error":"invalid_grant"}', False, False),
    (401, b'{"error":"invalid_grant"}', True, False),
    (400, b'{"error_description":"invalid_grant"}', True, False),
    (400, b"invalid_grant", True, False),
    (403, b'{"error":"access_denied"}', True, False),
])
async def test_oauth_disables_only_on_structured_policy_match(db, monkeypatch, status, body, auto_ban, disabled):
    email = "oauth@test"
    data = await store(db, email)
    post = AsyncMock(return_value=httpx.Response(status, content=body))
    monkeypatch.setattr(oauth, "post_async", post)
    monkeypatch.setattr(oauth, "get_oauth_proxy_url", AsyncMock(return_value=API_URL))
    context_token = manager.oauth_refresh_policy.set(ErrorPolicy(tuple(config.DEFAULT_UPSTREAM_ERROR_RULES), auto_ban))
    try:
        assert await manager.refresh_token(data, email) is None
    finally:
        manager.oauth_refresh_policy.reset(context_token)
    assert post.await_args.args[0] == f"{API_URL}/token"
    assert (await db.get_credential_state(email))["disabled"] is disabled


@pytest.mark.parametrize("delete_first", [False, True])
async def test_late_oauth_failure_cannot_disable_identical_reimport(db, monkeypatch, delete_first):
    email = "oauth@test"
    data = await store(db, email)
    started, release = asyncio.Event(), asyncio.Event()

    async def post(*args, **kwargs):
        started.set()
        await release.wait()
        return httpx.Response(400, json={"error": "invalid_grant"})

    monkeypatch.setattr(oauth, "post_async", post)
    monkeypatch.setattr(oauth, "get_oauth_proxy_url", AsyncMock(return_value=API_URL))
    context_token = manager.oauth_refresh_policy.set(ErrorPolicy(tuple(config.DEFAULT_UPSTREAM_ERROR_RULES), True))
    try:
        async with asyncio.TaskGroup() as group:
            refresh = group.create_task(manager.refresh_token(data, email))
            await started.wait()
            if delete_first:
                assert await db.delete_credential(email)
            await db.store_credential(email, data)
            release.set()
        assert refresh.result() is None
    finally:
        manager.oauth_refresh_policy.reset(context_token)
    assert (await db.get_credential_state(email))["disabled"] is False
