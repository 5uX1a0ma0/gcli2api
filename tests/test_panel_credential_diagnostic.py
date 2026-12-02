from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

import config
from src import google_oauth_api
from src.api import antigravity
from src.panel import creds
from src.storage import database as storage
from src.upstream_errors import ANTIGRAVITY_DOMAIN, ERROR_INFO


TARGET = "target@example.com"
OTHER = "other@example.com"
BASE_URL = "https://example.invalid"
MODEL = "gemini-3-example-flash"
DISCOVERED = {"gemini-3-example-flash-image": {}, MODEL: {}}
TEXT = {"response": {"candidates": [{"content": {"parts": [{"text": "OK"}]}}]}}


@pytest.fixture
async def diagnostic(monkeypatch, tmp_path):
    monkeypatch.delenv("POSTGRESQL_URI", raising=False)
    monkeypatch.setenv("CREDENTIALS_DIR", str(tmp_path))
    db = storage.Database()
    await db.initialize()
    monkeypatch.setattr(creds, "get_database", AsyncMock(return_value=db))
    monkeypatch.setattr(antigravity, "get_database", AsyncMock(return_value=db))
    monkeypatch.setattr(creds, "get_antigravity_api_url", AsyncMock(return_value=BASE_URL))
    monkeypatch.setattr(antigravity, "get_antigravity_api_url", AsyncMock(return_value=BASE_URL))
    monkeypatch.setattr(config, "get_antigravity_api_url", AsyncMock(return_value=BASE_URL))
    for email, token in ((TARGET, "target-token"), (OTHER, "other-token")):
        await db.store_credential(email, {
            "access_token": token,
            "refresh_token": token + "-refresh",
            "project_id": token + "-project",
            "expiry": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        })
    await db.update_credential_state(TARGET, {"error_codes": [503], "error_messages": {"503": "existing"}})
    # Any use of production error policy or credential routing fails this test.
    monkeypatch.setattr(antigravity.ErrorPolicy, "load", AsyncMock(side_effect=AssertionError("diagnostic loaded policy")))
    monkeypatch.setattr(db, "disable_credential_if_current", AsyncMock(side_effect=AssertionError("diagnostic disabled credential")))
    discovery = AsyncMock(return_value=httpx.Response(200, json={"models": DISCOVERED}))
    generation = AsyncMock(return_value=httpx.Response(200, json=TEXT))
    oauth = AsyncMock(side_effect=AssertionError("unexpected OAuth request"))
    monkeypatch.setattr(antigravity, "post_async", discovery)
    monkeypatch.setattr(creds, "post_async", generation)
    monkeypatch.setattr(google_oauth_api, "post_async", oauth)
    app = FastAPI()
    app.include_router(creds.router)
    app.dependency_overrides[creds.verify_panel_token] = lambda: "test-session"
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE_URL) as client:
            yield SimpleNamespace(db=db, discovery=discovery, generation=generation, oauth=oauth, client=client)
    finally:
        await db.close()


@pytest.mark.parametrize(("status", "reason", "domain", "outcome"), [
    (429, "QUOTA_EXHAUSTED", ANTIGRAVITY_DOMAIN, "quota_exhausted"),
    (429, "RATE_LIMIT_EXCEEDED", ANTIGRAVITY_DOMAIN, "rate_limited"),
    (429, "QUOTA_EXHAUSTED", "not-antigravity.invalid", "unknown_429"),
    (429, None, None, "unknown_429"),
    (401, None, None, "upstream_error"),
    (403, None, None, "upstream_error"),
    (503, None, None, "upstream_error"),
])
async def test_reports_generation_failure_without_routing(diagnostic, status, reason, domain, outcome):
    details = [{"@type": ERROR_INFO, "reason": reason, "domain": domain,
                "metadata": {"quotaResetDelay": "30s"}}] if reason else []
    diagnostic.generation.return_value = httpx.Response(
        status, json={"error": {"details": details}}, headers={"Retry-After": "5"},
    )
    response = await diagnostic.client.post(f"/creds/test/{TARGET}")
    assert response.status_code == 200
    data = response.json()
    assert data["success"] is False and data["outcome"] == outcome
    assert data["status_code"] == status and data["model"] == MODEL
    assert data["reason"] == (reason if domain == ANTIGRAVITY_DOMAIN else None)
    assert data["retry_after"] == 5
    assert (data["quota_reset_at"] is not None) == (outcome == "quota_exhausted")
    diagnostic.discovery.assert_awaited_once()
    diagnostic.generation.assert_awaited_once()
    assert diagnostic.discovery.call_args.kwargs["headers"]["Authorization"] == "Bearer target-token"
    assert diagnostic.generation.call_args.kwargs["headers"]["Authorization"] == "Bearer target-token"
    state = await diagnostic.db.get_credential_state(TARGET)
    assert not state["disabled"]
    assert state["error_codes"] == [503] and state["model_cooldowns"] == {}
    assert (await diagnostic.db.get_credential_errors(TARGET))["error_messages"] == {"503": "existing"}
    assert not (await diagnostic.db.get_credential_state(OTHER))["disabled"]


@pytest.mark.parametrize(("body", "outcome"), [
    (TEXT, "verified"),
    (TEXT["response"], "verified"),
    ({}, "unverified_response"),
    ({"response": {"candidates": [{"content": {"parts": [{"text": "hidden", "thought": True}]}}]}},
     "unverified_response"),
    ({"error": {"message": "covered error"}, **TEXT}, "unverified_response"),
])
async def test_only_generated_answer_text_verifies_credential(diagnostic, body, outcome):
    diagnostic.generation.return_value = httpx.Response(200, json=body)
    data = (await diagnostic.client.post(f"/creds/test/{TARGET}")).json()
    assert data["outcome"] == outcome and data["success"] == (outcome == "verified")
    assert diagnostic.generation.call_args.kwargs["json"]["model"] == MODEL
    assert diagnostic.generation.call_args.kwargs["json"]["project"] == "target-token-project"
    assert (await diagnostic.db.get_credential_state(TARGET))["error_codes"] == [503]


@pytest.mark.parametrize(("status", "models", "outcome"), [
    (403, {}, "discovery_error"),
    (200, {}, "no_text_model"),
    (200, {"gemini-3-foo-image": {}, "gemini-3-foo-tts": {}}, "no_text_model"),
])
async def test_no_generation_without_discovered_text_model(diagnostic, status, models, outcome):
    diagnostic.discovery.return_value = httpx.Response(status, json={"models": models})
    data = (await diagnostic.client.post(f"/creds/test/{TARGET}")).json()
    assert data["outcome"] == outcome and data["stage"] == "discovery"
    diagnostic.discovery.assert_awaited_once()
    diagnostic.generation.assert_not_awaited()
    assert not (await diagnostic.db.get_credential_state(TARGET))["disabled"]


async def test_diagnostic_does_not_generate_after_credential_changes(diagnostic):
    async def replace_during_discovery(**_kwargs):
        current = await diagnostic.db.get_credential(TARGET)
        await diagnostic.db.store_credential(TARGET, {**current, "access_token": "replacement"})
        return httpx.Response(200, json={"models": DISCOVERED})

    diagnostic.discovery.side_effect = replace_during_discovery
    data = (await diagnostic.client.post(f"/creds/test/{TARGET}")).json()
    assert not data["success"]
    assert data["outcome"] in {"credential_changed", "discovery_error"}
    diagnostic.discovery.assert_awaited_once()
    diagnostic.generation.assert_not_awaited()


async def test_generation_transport_error_is_not_retried(diagnostic):
    diagnostic.generation.side_effect = httpx.ConnectError("offline")
    data = (await diagnostic.client.post(f"/creds/test/{TARGET}")).json()
    assert not data["success"] and data["outcome"] == "transport_error"
    diagnostic.generation.assert_awaited_once()


@pytest.mark.parametrize("oauth_failed", [True, False])
async def test_expired_token_oauth_refresh_stays_on_tested_credential(diagnostic, oauth_failed):
    previous = await diagnostic.db.get_credential(TARGET)
    previous["expiry"] = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    await diagnostic.db.store_credential(TARGET, previous)
    diagnostic.oauth.side_effect = None
    diagnostic.oauth.return_value = (httpx.Response(400, json={"error": "invalid_grant"}) if oauth_failed else
                                     httpx.Response(200, json={"access_token": "new-token", "expires_in": 3600}))
    data = (await diagnostic.client.post(f"/creds/test/{TARGET}")).json()
    diagnostic.oauth.assert_awaited_once()
    assert diagnostic.oauth.call_args.kwargs["data"]["refresh_token"] == "target-token-refresh"
    if oauth_failed:
        assert data["outcome"] == "oauth_error" and data["reason"] == "invalid_grant" and data["status_code"] == 400
        diagnostic.discovery.assert_not_awaited()
        diagnostic.generation.assert_not_awaited()
    else:
        assert data["outcome"] == "verified"
        assert diagnostic.discovery.call_args.kwargs["headers"]["Authorization"] == "Bearer new-token"
        assert diagnostic.generation.call_args.kwargs["headers"]["Authorization"] == "Bearer new-token"
        assert (await diagnostic.db.get_credential(TARGET))["access_token"] == "new-token"
    assert not (await diagnostic.db.get_credential_state(TARGET))["disabled"]
