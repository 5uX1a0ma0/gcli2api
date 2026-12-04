"""Normalize Antigravity subscription tiers independently of model entitlements."""

TIERS = ("free", "plus", "pro", "ultra", "unknown")

_TIER_IDS = {
    "free-tier": "free",
    "plus-tier": "plus",
    "g1-plus-tier": "plus",
    "pro-tier": "pro",
    "g1-pro-tier": "pro",
    "helium-tier": "pro",
    "ultra-tier": "ultra",
    "g1-ultra-tier": "ultra",
}
_TIER_NAMES = {f"google ai {tier}": tier for tier in ("plus", "pro", "ultra")}


def normalize_tier(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip().lower()
    if value in TIERS and value != "unknown":
        return value
    return _TIER_IDS.get(value) or _TIER_NAMES.get(value)


def load_code_assist_tier(data: dict) -> str | None:
    for field in ("paidTier", "currentTier"):
        tier = data.get(field)
        if not isinstance(tier, dict) or not (tier.get("id") or tier.get("name")):
            continue
        tier_id = tier.get("id")
        recognized = normalize_tier(tier_id) or normalize_tier(tier.get("name"))
        if recognized:
            return recognized
        if isinstance(tier_id, str) and tier_id.strip().lower() == "standard-tier":
            return "pro" if field == "paidTier" else "free"
        # An unrecognized paid plan cannot be inferred from currentTier or quota names.
        return None
    return None
