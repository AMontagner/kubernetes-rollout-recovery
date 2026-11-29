"""Render a concise incident handoff from rollout evidence JSON files."""
import json
import sys
from pathlib import Path

from validate_recovery_comparison import validate


def load_json(path):
    with open(path, encoding="utf-8") as stream:
        return json.load(stream)


def bullet_list(values):
    return ", ".join(values) if values else "none"


def validate_source_reports(before, after, comparison):
    for label, report in (("before", before), ("after", after)):
        if not isinstance(report, dict) or report.get("schema_version") != 1:
            raise ValueError(f"{label} report has an unsupported schema")
        details = report.get("details")
        if not isinstance(details, dict) or not isinstance(details.get("snapshot_sha256"), str):
            raise ValueError(f"{label} report is missing details.snapshot_sha256")
    if comparison["before_snapshot_sha256"] != before["details"]["snapshot_sha256"]:
        raise ValueError("before snapshot fingerprint does not match the comparison")
    if comparison["after_snapshot_sha256"] != after["details"]["snapshot_sha256"]:
        raise ValueError("after snapshot fingerprint does not match the comparison")
    if comparison["state_transition"] != {"from": before.get("state"), "to": after.get("state")}:
        raise ValueError("state transition does not match the source reports")
    if comparison["severity_transition"] != {"from": before.get("severity"), "to": after.get("severity")}:
        raise ValueError("severity transition does not match the source reports")


def render(before, after, comparison, before_name="before.json", after_name="after.json"):
    validate(comparison)
    validate_source_reports(before, after, comparison)
    state = comparison["state_transition"]
    severity = comparison["severity_transition"]
    result = "recovered" if comparison["recovered"] else "recovery requires follow-up"
    recommended_action = after.get("recommended_action", "review the after snapshot")
    controller_message = after.get("message", "no controller message recorded")
    return "\n".join(
        [
            "# Rollout recovery handoff",
            "",
            f"**Result:** {result}",
            f"**State:** `{state['from']}` → `{state['to']}`",
            f"**Severity:** `{severity['from']}` → `{severity['to']}`",
            f"**Recommended action:** {recommended_action}",
            f"**Controller message:** {controller_message}",
            "",
            "## Evidence",
            "",
            f"- Before fingerprint: `{comparison['before_snapshot_sha256']}`",
            f"- After fingerprint: `{comparison['after_snapshot_sha256']}`",
            f"- Snapshot changed: `{str(comparison['snapshot_changed']).lower()}`",
            f"- Ready-ratio delta: `{comparison['ready_ratio_delta']}`",
            f"- Generation-lag delta: `{comparison['generation_lag_delta']}`",
            f"- Policy breaches cleared: {bullet_list(comparison['policy_breaches_cleared'])}",
            f"- Policy breaches added: {bullet_list(comparison['policy_breaches_added'])}",
            "",
            "## Handoff decision",
            "",
            (
                "The after snapshot is complete and breach-free; attach both snapshots to the incident record."
                if comparison["recovered"]
                else "Do not close the incident; collect a fresh snapshot and continue the recovery runbook."
            ),
            "",
            f"Evidence inputs: `{before_name}`, `{after_name}`; comparison schema `{comparison['schema_version']}`.",
            "",
        ]
    )


def main():
    if len(sys.argv) != 5:
        print("usage: render_recovery_handoff.py BEFORE.json AFTER.json COMPARISON.json OUTPUT.md", file=sys.stderr)
        return 2
    try:
        before_path, after_path, comparison_path, output_path = sys.argv[1:]
        before = load_json(before_path)
        after = load_json(after_path)
        comparison = load_json(comparison_path)
        output = render(before, after, comparison, Path(before_path).name, Path(after_path).name)
        with open(output_path, "w", encoding="utf-8") as stream:
            stream.write(output)
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as error:
        print(f"invalid recovery handoff inputs: {error}", file=sys.stderr)
        return 2
    print(f"recovery handoff -> {output_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
