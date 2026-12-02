"""Interpret upstream errors separately from configurable routing actions."""

import json
import math
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Mapping

import config


ERROR_INFO = "type.googleapis.com/google.rpc.ErrorInfo"
RETRY_INFO = "type.googleapis.com/google.rpc.RetryInfo"
ANTIGRAVITY_DOMAIN = "cloudcode-pa.googleapis.com"


def _duration(value: object) -> float | None:
    if not isinstance(value, str) or not re.fullmatch(r"(?:\d+(?:\.\d+)?[smhd])+", value):
        return None
    units = {"s": 1, "m": 60, "h": 3600, "d": 86400}
    seconds = sum(float(number) * units[unit]
                  for number, unit in re.findall(r"(\d+(?:\.\d+)?)([smhd])", value))
    return seconds if math.isfinite(seconds) and seconds > 0 else None


def _timestamp(value: object, now: float) -> float | None:
    try:
        if isinstance(value, str):
            date = datetime.fromisoformat(value.replace("Z", "+00:00"))
            stamp = date.replace(tzinfo=date.tzinfo or timezone.utc).timestamp()
        else:
            stamp = float(value)
        if math.isfinite(stamp) and stamp > now:
            datetime.fromtimestamp(stamp, timezone.utc)
            return stamp
    except (TypeError, ValueError, OverflowError, OSError):
        pass
    return None


def _retry_after(headers: Mapping[str, str] | None, now: float) -> float | None:
    value = next((v for k, v in (headers or {}).items() if k.lower() == "retry-after"), None)
    if value is None:
        return None
    try:
        stamp = _timestamp(now + float(value), now)
    except ValueError:
        try:
            date = parsedate_to_datetime(value)
            stamp = _timestamp(date.replace(tzinfo=date.tzinfo or timezone.utc).timestamp(), now)
        except (TypeError, ValueError, OverflowError, OSError):
            return None
    return stamp - now if stamp is not None else None


@dataclass(frozen=True)
class UpstreamFailure:
    status: int
    reason: str | None = None
    quota_reset_at: float | None = None
    retry_after: float | None = None


def parse_upstream_failure(stage: str, status: int, body: str | bytes | dict,
                           headers: Mapping[str, str] | None = None) -> UpstreamFailure:
    try:
        root = body if isinstance(body, dict) else json.loads(body)
    except (TypeError, ValueError):
        root = {}
    error = root.get("error") if isinstance(root, dict) else None
    now = time.time()
    if stage == "oauth":
        return UpstreamFailure(status, error if isinstance(error, str) else None,
                               retry_after=_retry_after(headers, now))

    details = error.get("details") if isinstance(error, dict) else None
    details = [item for item in details if isinstance(item, dict)] if isinstance(details, list) else []
    infos = [item for item in details if item.get("@type") == ERROR_INFO
             and item.get("domain") == ANTIGRAVITY_DOMAIN and isinstance(item.get("reason"), str)]
    reasons = {item["reason"] for item in infos}
    reason = next(iter(reasons)) if len(reasons) == 1 else None
    retry_after = next((delay for item in details if item.get("@type") == RETRY_INFO
                        if (delay := _duration(item.get("retryDelay"))) is not None), None)
    if retry_after is None:
        retry_after = _retry_after(headers, now)

    reset = None
    if status == 429 and reason == "QUOTA_EXHAUSTED":
        metadata = [item["metadata"] for item in infos if isinstance(item.get("metadata"), dict)]
        reset = next((stamp for row in metadata for key in ("quotaResetTimeStamp", "quotaResetTimestamp")
                      if (stamp := _timestamp(row.get(key), now)) is not None), None)
        if reset is None:
            reset = next((stamp for row in metadata if (delay := _duration(row.get("quotaResetDelay")))
                          and (stamp := _timestamp(now + delay, now)) is not None), None)
    return UpstreamFailure(status, reason, reset, retry_after)


@dataclass(frozen=True)
class ErrorAction:
    disable: bool = False
    retry: str | None = None  # same, switch, or legacy (prefer switch, permit same)


_ACTIONS = {
    "return": ErrorAction(), "retry": ErrorAction(retry="same"),
    "switch": ErrorAction(retry="switch"), "disable": ErrorAction(disable=True),
    "disable_and_switch": ErrorAction(disable=True, retry="switch"),
}


@dataclass(frozen=True)
class ErrorPolicy:
    rules: tuple[dict, ...]
    auto_ban: bool
    legacy_disable: set[int] | None = None
    legacy_retry: set[int] | None = None

    @classmethod
    async def load(cls):
        rules = await config.get_upstream_error_rules()
        enabled = await config.get_auto_ban_enabled()
        if rules is not None:
            return cls(tuple(rules), enabled)
        disabled, retries = await config.get_legacy_upstream_error_codes()
        return cls(tuple(config.DEFAULT_UPSTREAM_ERROR_RULES), enabled, disabled, retries)

    def action(self, stage: str, failure: UpstreamFailure) -> ErrorAction:
        return self._action(stage, failure, self._matching_rule(stage, failure) or "return")

    def matched_action(self, stage: str, failure: UpstreamFailure) -> ErrorAction | None:
        """Distinguish an explicit return rule from a status with no matching rule."""
        rule = self._matching_rule(stage, failure)
        return self._action(stage, failure, rule) if rule is not None else None

    def _matching_rule(self, stage: str, failure: UpstreamFailure) -> str | None:
        default = None
        for rule in self.rules:
            if rule["stage"] != stage or rule["status"] != failure.status:
                continue
            reason = rule.get("reason")
            if reason and reason.casefold() == (failure.reason or "").casefold():
                return rule["action"]
            if not reason:
                default = rule["action"]
        return default

    def _action(self, stage: str, failure: UpstreamFailure, rule: str) -> ErrorAction:
        action = _ACTIONS[rule]
        disable, retry = action.disable, action.retry
        if stage == "generation":
            if self.legacy_disable is not None:
                disable = failure.status in self.legacy_disable
                if action.disable and not disable:
                    retry = None
            if self.legacy_retry is not None:
                retry = "legacy" if failure.status in self.legacy_retry else None
                if disable and retry == "legacy":
                    retry = "switch"
        return ErrorAction(disable and self.auto_ban, retry)

    @property
    def retry_transport_failure(self) -> bool:
        # Local failures never trigger upstream credential actions.
        return self.legacy_retry is None or 500 in self.legacy_retry
