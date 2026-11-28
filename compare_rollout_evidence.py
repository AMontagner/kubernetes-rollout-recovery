"""Compare two rollout_status.py JSON reports without cluster access."""
import argparse
import json
import sys


def load_report(path):
    with open(path, encoding="utf-8") as stream:
        report = json.load(stream)
    details = report.get("details", {})
    if report.get("schema_version") != 1:
        raise ValueError("unsupported report schema_version")
    if not isinstance(details, dict):
        raise ValueError("details must be an object")
    required = ("snapshot_sha256", "ready_ratio", "generation_lag", "policy_breaches")
    if any(field not in details for field in required):
        raise ValueError("report details are missing comparison fields")
    if not isinstance(details["policy_breaches"], list) or any(
        not isinstance(item, str) for item in details["policy_breaches"]
    ):
        raise ValueError("details.policy_breaches must be a list of strings")
    return report


def compare(before, after):
    before_details = before["details"]
    after_details = after["details"]
    before_breaches = set(before_details["policy_breaches"])
    after_breaches = set(after_details["policy_breaches"])
    return {
        "schema_version": 1,
        "before_snapshot_sha256": before_details["snapshot_sha256"],
        "after_snapshot_sha256": after_details["snapshot_sha256"],
        "snapshot_changed": before_details["snapshot_sha256"] != after_details["snapshot_sha256"],
        "state_transition": {"from": before.get("state"), "to": after.get("state")},
        "severity_transition": {"from": before.get("severity"), "to": after.get("severity")},
        "ready_ratio_delta": round(after_details["ready_ratio"] - before_details["ready_ratio"], 6),
        "generation_lag_delta": after_details["generation_lag"] - before_details["generation_lag"],
        "policy_breaches_cleared": sorted(before_breaches - after_breaches),
        "policy_breaches_added": sorted(after_breaches - before_breaches),
        "recovered": (
            after.get("state") == "complete"
            and after.get("severity") == "info"
            and not after_breaches
        ),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("before", help="JSON report captured before remediation")
    parser.add_argument("after", help="JSON report captured after remediation")
    args = parser.parse_args()
    try:
        result = compare(load_report(args.before), load_report(args.after))
    except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError) as error:
        print(f"invalid rollout report: {error}", file=sys.stderr)
        return 2
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())

