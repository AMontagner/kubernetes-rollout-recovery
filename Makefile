.PHONY: test lint-shell fixtures metrics schema alerts comparison-schema compare handoff verify

test:
	python3 -m unittest -v

lint-shell:
	bash -n verify_rollout.sh

fixtures:
	@set -eu; \
	for spec in "healthy.json 0 complete" "stalled-replica-failure.json 2 stalled" "waiting-available.json 1 waiting" "waiting-unavailable.json 1 waiting" "stale-generation.json 1 waiting"; do \
		set -- $$spec; file=$$1; expected_code=$$2; expected_state=$$3; \
		code=0; output=$$(python3 rollout_status.py --json < fixtures/$$file) || code=$$?; \
		test "$$code" -eq "$$expected_code" || { echo "$$file: expected exit $$expected_code, got $$code" >&2; exit 1; }; \
		state=$$(printf '%s\n' "$$output" | python3 -c 'import json, sys; print(json.load(sys.stdin)["state"])'); \
		test "$$state" = "$$expected_state" || { echo "$$file: expected state $$expected_state, got $$state" >&2; exit 1; }; \
		printf '%s -> exit %s (%s)\n' "$$file" "$$code" "$$state"; \
	done

metrics:
	@set -eu; \
	output=$$(python3 rollout_status.py --metrics < fixtures/healthy.json); \
	printf '%s\n' "$$output" | grep -Fx 'rollout_state_code 0' >/dev/null; \
	printf '%s\n' "$$output" | grep -Fx 'rollout_generation_lag 0' >/dev/null; \
	printf '%s\n' "$$output" | grep -Fx '# HELP rollout_ready_gap Desired replicas minus Ready replicas, clamped at zero.' >/dev/null; \
	printf '%s\n' "$$output" | grep -Fx 'rollout_unavailable_replicas 0' >/dev/null; \
	policy_code=0; policy_output=$$(python3 rollout_status.py --metrics --min-ready-replicas 2 --max-generation-lag 0 < fixtures/stale-generation.json) || policy_code=$$?; \
	test "$$policy_code" -eq 6; \
	printf '%s\n' "$$policy_output" | grep -Fx 'rollout_ready_guard_passed 0' >/dev/null; \
	printf '%s\n' "$$policy_output" | grep -Fx 'rollout_generation_lag_guard_passed 0' >/dev/null; \
	printf '%s\n' "$$policy_output" | grep -Fx 'rollout_unavailable_guard_passed -1' >/dev/null; \
	impact_code=0; impact_output=$$(python3 rollout_status.py --metrics --max-unavailable-replicas 0 < fixtures/waiting-unavailable.json) || impact_code=$$?; \
	test "$$impact_code" -eq 1; \
	printf '%s\n' "$$impact_output" | grep -Fx 'rollout_unavailable_guard_passed 0' >/dev/null; \
	echo "metrics contract -> healthy"

schema:
	@python3 -c 'import json; s=json.load(open("report.schema.json")); assert s["$$schema"].endswith("/schema"); assert s["properties"]["schema_version"]["const"] == 1; assert set(("schema_version", "state", "severity", "exit_code", "message", "recommended_action", "details")) <= set(s["required"]); print("report schema contract -> valid")'

alerts:
	@set -eu; file=observability/rollout-alerts.yaml; test -s "$$file"; for alert in RolloutRecoveryCritical RolloutControllerConvergenceBreached RolloutUnavailableBudgetBreached RolloutReadinessBudgetBreached; do grep -Fx "      - alert: $$alert" "$$file" >/dev/null; done; for expression in 'rollout_severity_info{severity="critical"} == 1' 'rollout_generation_lag_guard_passed == 0' 'rollout_unavailable_guard_passed == 0' 'rollout_ready_guard_passed == 0'; do grep -F "expr: $$expression" "$$file" >/dev/null; done; echo "alert rules contract -> valid"

comparison-schema:
	@python3 -c 'import json; s=json.load(open("recovery-comparison.schema.json")); assert s["$$schema"].endswith("/schema"); assert s["properties"]["schema_version"]["const"] == 1; required=set(s["required"]); assert {"before_snapshot_sha256", "after_snapshot_sha256", "recovered"} <= required; print("recovery comparison schema contract -> valid")'

compare:
	@set -eu; temp_dir=$$(mktemp -d); trap 'rm -rf "$$temp_dir"' EXIT; code=0; python3 rollout_status.py --json < fixtures/stalled-replica-failure.json >"$$temp_dir/before.json" || code=$$?; test "$$code" -eq 2; code=0; python3 rollout_status.py --json --expect-image web nginx:1.28-alpine --expect-revision 7 < fixtures/rollback-verified.json >"$$temp_dir/after.json" || code=$$?; test "$$code" -eq 0; python3 compare_rollout_evidence.py "$$temp_dir/before.json" "$$temp_dir/after.json" >"$$temp_dir/comparison.json"; python3 validate_recovery_comparison.py "$$temp_dir/comparison.json"; grep -F '"recovered": true' "$$temp_dir/comparison.json" >/dev/null

handoff:
	@set -eu; temp_dir=$$(mktemp -d); trap 'rm -rf "$$temp_dir"' EXIT; code=0; python3 rollout_status.py --json < fixtures/stalled-replica-failure.json >"$$temp_dir/before.json" || code=$$?; test "$$code" -eq 2; code=0; python3 rollout_status.py --json --expect-image web nginx:1.28-alpine --expect-revision 7 < fixtures/rollback-verified.json >"$$temp_dir/after.json" || code=$$?; test "$$code" -eq 0; python3 compare_rollout_evidence.py "$$temp_dir/before.json" "$$temp_dir/after.json" >"$$temp_dir/comparison.json"; python3 render_recovery_handoff.py "$$temp_dir/before.json" "$$temp_dir/after.json" "$$temp_dir/comparison.json" "$$temp_dir/handoff.md"; grep -Fx '**Result:** recovered' "$$temp_dir/handoff.md" >/dev/null; echo "recovery handoff contract -> valid"

verify: lint-shell fixtures metrics schema alerts comparison-schema compare handoff test




