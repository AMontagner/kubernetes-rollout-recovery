"""Validate the machine-readable rollout recovery comparison contract."""
import json
import math
import sys


REQUIRED_KEYS = {
    "schema_version",
    "before_snapshot_sha256",
    "after_snapshot_sha256",
    "snapshot_changed",
    "state_transition",
    "severity_transition",
    "ready_ratio_delta",
    "generation_lag_delta",
    "policy_breaches_cleared",
    "policy_breaches_added",
    "recovered",
}
TRANSITION_KEYS = {"from", "to"}


def validate(comparison):
    if not isinstance(comparison, dict):
        raise ValueError("comparison must be an object")
    missing = REQUIRED_KEYS - comparison.keys()
    if missing:
        raise ValueError(f"comparison is missing keys: {', '.join(sorted(missing))}")
    if comparison["schema_version"] != 1:
        raise ValueError("unsupported comparison schema_version")
    for field in ("before_snapshot_sha256", "after_snapshot_sha256"):
        value = comparison[field]
        if not isinstance(value, str) or len(value) != 64 or any(
            character not in "0123456789abcdef" for character in value
        ):
            raise ValueError(f"{field} must be a lowercase SHA-256 fingerprint")
    if comparison["snapshot_changed"] != (
        comparison["before_snapshot_sha256"] != comparison["after_snapshot_sha256"]
    ):
        raise ValueError("snapshot_changed does not match the evidence fingerprints")
    for field in ("state_transition", "severity_transition"):
        transition = comparison[field]
        if not isinstance(transition, dict) or set(transition) != TRANSITION_KEYS:
            raise ValueError(f"{field} must contain exactly from and to")
        if any(not isinstance(transition[key], str) for key in TRANSITION_KEYS):
            raise ValueError(f"{field} values must be strings")
    for field in ("ready_ratio_delta", "generation_lag_delta"):
        value = comparison[field]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ValueError(f"{field} must be a finite number")
    for field in ("policy_breaches_cleared", "policy_breaches_added"):
        value = comparison[field]
        if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
            raise ValueError(f"{field} must be a list of strings")
    if not isinstance(comparison["recovered"], bool):
        raise ValueError("recovered must be a boolean")
    if comparison["recovered"] and (
        comparison["state_transition"]["to"] != "complete"
        or comparison["severity_transition"]["to"] != "info"
        or comparison["policy_breaches_added"]
    ):
        raise ValueError("recovered comparisons must end complete, info, and breach-free")


def main():
    if len(sys.argv) != 2:
        print("usage: validate_recovery_comparison.py COMPARISON.json", file=sys.stderr)
        return 2
    try:
        with open(sys.argv[1], encoding="utf-8") as stream:
            comparison = json.load(stream)
        validate(comparison)
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as error:
        print(f"invalid recovery comparison: {error}", file=sys.stderr)
        return 2
    print("recovery comparison contract -> valid")
    return 0


if __name__ == "__main__":
    sys.exit(main())
