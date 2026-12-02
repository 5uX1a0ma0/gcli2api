"""Explicit upstream policy and legacy settings through the local admin API."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

import config
from src.panel import config_routes
from src.storage.database import Database


@pytest.fixture
async def policy_settings(monkeypatch, tmp_path):
    for name in (*config.ENV_MAPPINGS, "POSTGRESQL_URI"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CREDENTIALS_DIR", str(tmp_path))
    monkeypatch.setattr(config, "_config_initialized", False)
    monkeypatch.setattr(config, "_config_cache", {})
    database = Database()
    await database.initialize()
    monkeypatch.setattr(config, "get_database", AsyncMock(return_value=database))
    monkeypatch.setattr(config_routes, "get_database", AsyncMock(return_value=database))

    async def seed(values):
        for key, value in values.items():
            await database.set_config(key, value)
        await config.reload_config()

    app = FastAPI()
    app.include_router(config_routes.router)
    app.dependency_overrides[config_routes.verify_panel_token] = lambda: "test-token"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://panel.test",
    ) as client:
        yield SimpleNamespace(db=database, client=client, seed=seed)
    await database.close()


def test_default_preset_exact_matches():
    expected = {
        ("generation", 401, None): "disable_and_switch",
        ("generation", 403, None): "disable_and_switch",
        ("generation", 429, "QUOTA_EXHAUSTED"): "switch",
        ("generation", 429, "RATE_LIMIT_EXCEEDED"): "retry",
        ("generation", 500, None): "retry",
        ("generation", 502, None): "retry",
        ("generation", 503, None): "retry",
        ("discovery", 401, None): "disable_and_switch",
        ("discovery", 403, None): "disable_and_switch",
        ("oauth", 400, "invalid_grant"): "disable_and_switch",
    }
    assert config.validate_upstream_error_rules(config.DEFAULT_UPSTREAM_ERROR_RULES) == config.DEFAULT_UPSTREAM_ERROR_RULES
    assert {
        (rule["stage"], rule["status"], rule.get("reason")): rule["action"]
        for rule in config.DEFAULT_UPSTREAM_ERROR_RULES
    } == expected


async def test_fresh_get_and_roundtrip_save_do_not_install_implicit_rules(policy_settings):
    assert await config.get_upstream_error_rules() is None
    assert await config.get_legacy_upstream_error_codes() == (None, None)
    assert await config.get_auto_ban_enabled() is True
    payload = (await policy_settings.client.get("/config/get")).json()
    assert payload["upstream_error_rule_defaults"] == config.DEFAULT_UPSTREAM_ERROR_RULES
    assert await policy_settings.db.get_all_config() == {}
    unchanged = {"upstream_error_rules", "auto_ban_error_codes", "retry_error_codes"}
    assert unchanged.isdisjoint(payload["config"])
    response = await policy_settings.client.post("/config/save", json={"config": {
        **payload["config"], "host": "test.local",
    }})
    assert response.status_code == 200
    assert unchanged.isdisjoint(await policy_settings.db.get_all_config())


async def test_explicit_rules_hot_reload_and_restore_without_changing_legacy(policy_settings):
    legacy = {"auto_ban_error_codes": [401], "retry_error_codes": []}
    await policy_settings.seed(legacy)
    rules = [
        {"stage": "generation", "status": 429, "action": "return"},
        {"stage": "generation", "status": 429, "reason": " SAMPLE_REASON ", "action": "retry"},
        {"stage": "discovery", "status": 404, "action": "disable"},
        {"stage": "oauth", "status": 599, "action": "switch"},
    ]
    response = await policy_settings.client.post("/config/save", json={"config": {"upstream_error_rules": rules}})
    assert response.status_code == 200
    rules[1]["reason"] = "SAMPLE_REASON"
    assert response.json()["saved_config"]["upstream_error_rules"] == rules
    assert await config.get_upstream_error_rules() == rules
    assert await config.get_legacy_upstream_error_codes() == ({401}, set())
    assert (await policy_settings.client.get("/config/get")).json()["config"]["upstream_error_rules"] == rules

    response = await policy_settings.client.post("/config/save", json={"config": {"upstream_error_rules": []}})
    assert response.status_code == 200
    assert await config.get_upstream_error_rules() == []
    assert (await policy_settings.client.get("/config/get")).json()["config"]["upstream_error_rules"] == []

    response = await policy_settings.client.post("/config/save", json={"config": {"upstream_error_rules": None}})
    assert response.status_code == 200
    assert await config.get_upstream_error_rules() is None
    stored = await policy_settings.db.get_all_config()
    assert "upstream_error_rules" not in stored
    assert {key: stored[key] for key in legacy} == legacy
    assert (await policy_settings.client.get("/config/get")).json()["upstream_error_rule_defaults"] == config.DEFAULT_UPSTREAM_ERROR_RULES


async def test_environment_precedence_and_lock(policy_settings, monkeypatch):
    stored_rules = [{"stage": "oauth", "status": 402, "action": "return"}]
    await policy_settings.seed({"upstream_error_rules": stored_rules})
    env_rules = [{"stage": "generation", "status": 400, "action": "retry"}]
    monkeypatch.setenv("UPSTREAM_ERROR_RULES", json.dumps(env_rules))
    assert await config.get_upstream_error_rules() == env_rules
    payload = (await policy_settings.client.get("/config/get")).json()
    assert payload["config"]["upstream_error_rules"] == env_rules
    assert "upstream_error_rules" in payload["env_locked"]

    monkeypatch.setenv("UPSTREAM_ERROR_RULES", "[]")
    assert await config.get_upstream_error_rules() == []
    response = await policy_settings.client.post("/config/save", json={"config": {"upstream_error_rules": None}})
    assert response.status_code == 200
    assert "upstream_error_rules" not in response.json()["saved_config"]
    assert (await policy_settings.db.get_all_config())["upstream_error_rules"] == stored_rules

    monkeypatch.setenv("UPSTREAM_ERROR_RULES", "broken")
    assert await config.get_upstream_error_rules() == stored_rules
    payload = (await policy_settings.client.get("/config/get")).json()
    assert "upstream_error_rules" not in payload["env_locked"]
    await policy_settings.seed({"upstream_error_rules": [{"invalid": True}]})
    assert await config.get_upstream_error_rules() is None
    assert "upstream_error_rules" not in (await policy_settings.client.get("/config/get")).json()["config"]


async def test_explicit_legacy_precedence_and_auto_ban_optout(policy_settings, monkeypatch):
    await policy_settings.seed({"auto_ban_error_codes": [403], "retry_error_codes": [], "auto_ban_enabled": False})
    assert await config.get_legacy_upstream_error_codes() == ({403}, set())
    assert await config.get_auto_ban_enabled() is False
    monkeypatch.setenv("AUTO_BAN_ERROR_CODES", "[]")
    monkeypatch.setenv("RETRY_ERROR_CODES", "429, 502")
    monkeypatch.setenv("AUTO_BAN", "true")
    assert await config.get_legacy_upstream_error_codes() == (set(), {429, 502})
    assert await config.get_auto_ban_enabled() is True
    monkeypatch.setenv("AUTO_BAN_ERROR_CODES", "invalid")
    monkeypatch.setenv("AUTO_BAN", "false")
    assert await config.get_legacy_upstream_error_codes() == ({403}, {429, 502})
    assert await config.get_auto_ban_enabled() is False


RULE = {"stage": "generation", "status": 403, "action": "disable"}


@pytest.mark.parametrize("rules", [
    {}, "[]", False, [RULE, {}], [{**RULE, "typo": "value"}],
    [{**RULE, "stage": "other"}], [{**RULE, "action": "ban"}],
    [{**RULE, "status": 399}], [{**RULE, "status": 600}], [{**RULE, "status": True}],
    [{**RULE, "status": "404"}], [{**RULE, "status": 403.0}],
    [{**RULE, "reason": None}], [{**RULE, "reason": " "}],
    [RULE, {**RULE, "action": "retry"}],
    [{**RULE, "reason": "Example"}, {**RULE, "reason": " example "}],
])
async def test_invalid_rules_reject_the_entire_save(policy_settings, rules):
    await policy_settings.seed({"host": "original"})
    response = await policy_settings.client.post("/config/save", json={"config": {
        "host": "changed", "upstream_error_rules": rules,
    }})
    assert response.status_code == 400
    assert await policy_settings.db.get_all_config() == {"host": "original"}
