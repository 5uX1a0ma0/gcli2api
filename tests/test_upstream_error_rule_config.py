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
from src.upstream_errors import ErrorAction, ErrorPolicy, parse_upstream_failure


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
    assert await config.get_upstream_max_retries() == 5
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


async def test_retired_status_lists_are_inert_even_when_using_defaults(policy_settings, monkeypatch):
    legacy = {"auto_ban_error_codes": [418], "retry_error_codes": [418]}
    await policy_settings.seed(legacy)
    monkeypatch.setenv("AUTO_BAN_ERROR_CODES", "[]")
    monkeypatch.setenv("RETRY_ERROR_CODES", "418")

    def action(policy, status):
        return policy.action("generation", parse_upstream_failure("generation", status, {}))

    policy = await ErrorPolicy.load()
    assert action(policy, 418) == ErrorAction()
    assert action(policy, 403) == ErrorAction(disable=True, retry="switch")
    monkeypatch.setenv("AUTO_BAN", "false")
    assert action(await ErrorPolicy.load(), 403) == ErrorAction(retry="switch")

    payload = (await policy_settings.client.get("/config/get")).json()
    assert set(legacy).isdisjoint(payload["config"])
    assert set(legacy).isdisjoint(payload["env_locked"])
    response = await policy_settings.client.post("/config/save", json={"config": {
        "upstream_error_rules": [], "auto_ban_error_codes": "bad", "retry_error_codes": [403],
    }})
    assert response.status_code == 200
    assert set(legacy).isdisjoint(response.json()["saved_config"])
    assert {key: await policy_settings.db.get_config(key) for key in legacy} == legacy
    assert action(await ErrorPolicy.load(), 403) == ErrorAction()


async def test_max_retries_legacy_fallback_env_lock_and_migration(policy_settings, monkeypatch):
    await policy_settings.seed({"retry_429_max_retries": 3})
    payload = (await policy_settings.client.get("/config/get")).json()
    assert payload["config"]["upstream_max_retries"] == 3
    assert "retry_429_max_retries" not in payload["config"]
    monkeypatch.setenv("RETRY_429_MAX_RETRIES", "8")
    payload = (await policy_settings.client.get("/config/get")).json()
    assert payload["config"]["upstream_max_retries"] == 8
    assert "upstream_max_retries" in payload["env_locked"]
    monkeypatch.setenv("UPSTREAM_MAX_RETRIES", "0")
    assert await config.get_upstream_max_retries() == 0
    response = await policy_settings.client.post("/config/save", json={"config": {"upstream_max_retries": 2}})
    assert response.status_code == 200
    assert "upstream_max_retries" not in response.json()["saved_config"]
    assert "upstream_max_retries" not in await policy_settings.db.get_all_config()

    monkeypatch.setenv("UPSTREAM_MAX_RETRIES", "-1")
    payload = (await policy_settings.client.get("/config/get")).json()
    assert payload["config"]["upstream_max_retries"] == 3
    assert "upstream_max_retries" not in payload["env_locked"]
    response = await policy_settings.client.post("/config/save", json={"config": {"host": "changed"}})
    assert response.json()["saved_config"]["upstream_max_retries"] == 3
    response = await policy_settings.client.post("/config/save", json={"config": {"retry_429_max_retries": 2}})
    assert response.json()["saved_config"]["upstream_max_retries"] == 2
    assert await config.get_upstream_max_retries() == 2


@pytest.mark.parametrize("value", [-1, True, 0.5, "2", None])
async def test_max_retries_rejects_invalid_values(policy_settings, value):
    response = await policy_settings.client.post("/config/save", json={"config": {"upstream_max_retries": value}})
    assert response.status_code == 400
    assert await policy_settings.db.get_all_config() == {}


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
