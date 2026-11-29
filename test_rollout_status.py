"""Verify the exit codes consumed by CI and recovery scripts."""
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest


CHECKER = Path(__file__).with_name("rollout_status.py")
WRAPPER = Path(__file__).with_name("verify_rollout.sh")
COMPARATOR = Path(__file__).with_name("compare_rollout_evidence.py")
COMPARISON_VALIDATOR = Path(__file__).with_name("validate_recovery_comparison.py")
HANDOFF_RENDERER = Path(__file__).with_name("render_recovery_handoff.py")


class RolloutStatusCLI(unittest.TestCase):
    def run_checker(self, snapshot, *args):
        return subprocess.run(
            [sys.executable, str(CHECKER), *args], input=snapshot, text=True,
            capture_output=True, timeout=5,
        )

    def test_rollout_states(self):
        deployment = {
            "kind": "Deployment",
            "metadata": {"generation": 2},
            "spec": {"replicas": 2},
        }
        healthy = {
            "observedGeneration": 2,
            "replicas": 2,
            "updatedReplicas": 2,
            "availableReplicas": 2,
        }
        expired = [{
            "type": "Progressing",
            "status": "False",
            "reason": "ProgressDeadlineExceeded",
        }]
        cases = [
            ("healthy", healthy, 0, "rollout complete"),
            ("old replica remains", dict(healthy, replicas=3), 1, "waiting"),
            ("updated replicas unavailable", dict(healthy, availableReplicas=1), 1, "waiting"),
            ("deadline exceeded", dict(healthy, conditions=expired), 2, "progress deadline"),
            ("availability condition", dict(healthy, conditions=[{"type": "Available", "status": "False"}]), 1, "Available condition"),
            ("replica failure", dict(healthy, conditions=[{"type": "ReplicaFailure", "status": "True", "reason": "FailedCreate"}]), 2, "replica failure: FailedCreate"),
            ("stale deadline", dict(healthy, observedGeneration=1, conditions=expired), 1, "latest generation"),
        ]
        for name, status, code, message in cases:
            with self.subTest(name=name):
                result = self.run_checker(json.dumps(dict(deployment, status=status)))
                self.assertEqual(result.returncode, code, result)
                self.assertIn(message, result.stdout)
                self.assertEqual(result.stderr, "")

    def test_invalid_input(self):
        for snapshot in ("{", '{"kind":"Pod"}', '{"kind":"Deployment"}'):
            with self.subTest(snapshot=snapshot):
                result = self.run_checker(snapshot)
                self.assertEqual(result.returncode, 3, result)
                self.assertEqual(result.stdout, "")
                self.assertIn("invalid Deployment snapshot", result.stderr)

    def test_committed_fixtures(self):
        cases = (
            ("healthy.json", 0, "complete"),
            ("stalled-replica-failure.json", 2, "stalled"),
            ("waiting-available.json", 1, "waiting"),
            ("waiting-unavailable.json", 1, "waiting"),
            ("stale-generation.json", 1, "waiting"),
        )
        for filename, code, state in cases:
            with self.subTest(filename=filename):
                fixture = Path(__file__).with_name("fixtures") / filename
                result = subprocess.run([sys.executable, str(CHECKER), "--json"], input=fixture.read_text(), text=True, capture_output=True, timeout=5)
                self.assertEqual(result.returncode, code, result)
                self.assertEqual(json.loads(result.stdout)["state"], state)

    def test_committed_rollback_evidence(self):
        fixture = Path(__file__).with_name("fixtures") / "rollback-verified.json"
        result = subprocess.run(
            [sys.executable, str(CHECKER), "--json", "--expect-image", "web", "nginx:1.28-alpine", "--expect-revision", "7"],
            input=fixture.read_text(), text=True, capture_output=True, timeout=5,
        )
        report = json.loads(result.stdout)
        self.assertEqual(result.returncode, 0, result)
        self.assertEqual(report["state"], "complete")
        self.assertEqual(report["details"]["deployment_revision"], "7")
        self.assertEqual(report["details"]["container_images"], {"web": "nginx:1.28-alpine"})
        fingerprint = report["details"]["snapshot_sha256"]
        self.assertEqual(len(fingerprint), 64)
        self.assertTrue(all(character in "0123456789abcdef" for character in fingerprint))
        repeated = self.run_checker(
            fixture.read_text(), "--json", "--expect-image", "web", "nginx:1.28-alpine", "--expect-revision", "7"
        )
        self.assertEqual(json.loads(repeated.stdout)["details"]["snapshot_sha256"], fingerprint)
        self.assertIn("rollout complete", report["message"])

    def test_wrapper_propagates_rollback_guards(self):
        fixture = Path(__file__).with_name("fixtures") / "rollback-verified.json"
        with tempfile.TemporaryDirectory() as temp_dir:
            kubectl = Path(temp_dir) / "kubectl"
            kubectl.write_text(f"#!/bin/sh\ncat {shlex.quote(str(fixture))}\n")
            kubectl.chmod(0o755)
            environment = os.environ.copy()
            environment["PATH"] = f"{temp_dir}{os.pathsep}{environment['PATH']}"
            for expected_revision, code, state in (("7", 0, "complete"), ("6", 5, "revision_mismatch")):
                with self.subTest(expected_revision=expected_revision):
                    result = subprocess.run(
                        ["bash", str(WRAPPER), "rollout-recovery", "rollout-web", "web", "nginx:1.28-alpine", "4", expected_revision],
                        cwd=CHECKER.parent, env=environment, text=True,
                        capture_output=True, timeout=5,
                    )
                    report = json.loads(result.stdout)
                    self.assertEqual(result.returncode, code, result)
                    self.assertEqual(report["state"], state)
                    self.assertEqual(report["details"]["deployment_revision"], "7")

    def test_wrapper_preserves_evidence_snapshot_on_failed_verification(self):
        fixture = Path(__file__).with_name("fixtures") / "rollback-verified.json"
        with tempfile.TemporaryDirectory() as temp_dir:
            kubectl = Path(temp_dir) / "kubectl"
            evidence = Path(temp_dir) / "evidence" / "deployment.json"
            evidence.parent.mkdir()
            kubectl.write_text(f"#!/bin/sh\ncat {shlex.quote(str(fixture))}\n")
            kubectl.chmod(0o755)
            environment = os.environ.copy()
            environment["PATH"] = f"{temp_dir}{os.pathsep}{environment['PATH']}"
            result = subprocess.run(
                ["bash", str(WRAPPER), "rollout-recovery", "rollout-web", "web", "nginx:1.28-alpine", "4", "6", str(evidence)],
                cwd=CHECKER.parent, env=environment, text=True,
                capture_output=True, timeout=5,
            )
            self.assertEqual(result.returncode, 5, result)
            self.assertTrue(evidence.exists())
            self.assertEqual(json.loads(evidence.read_text())["metadata"]["generation"], 4)

    def test_wrapper_propagates_observed_generation_guard(self):
        fixture = Path(__file__).with_name("fixtures") / "rollback-verified.json"
        with tempfile.TemporaryDirectory() as temp_dir:
            kubectl = Path(temp_dir) / "kubectl"
            kubectl.write_text(f"#!/bin/sh\ncat {shlex.quote(str(fixture))}\n")
            kubectl.chmod(0o755)
            environment = os.environ.copy()
            environment["PATH"] = f"{temp_dir}{os.pathsep}{environment['PATH']}"
            for expected_observed, code, state in (("4", 0, "complete"), ("3", 6, "observed_generation_mismatch")):
                with self.subTest(expected_observed=expected_observed):
                    result = subprocess.run(
                        ["bash", str(WRAPPER), "rollout-recovery", "rollout-web", "web", "nginx:1.28-alpine", "4", "7", "", expected_observed],
                        cwd=CHECKER.parent, env=environment, text=True,
                        capture_output=True, timeout=5,
                    )
                    report = json.loads(result.stdout)
                    self.assertEqual(result.returncode, code, result)
                    self.assertEqual(report["state"], state)

    def test_wrapper_reports_capture_failure_as_json(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            kubectl = Path(temp_dir) / "kubectl"
            kubectl.write_text("#!/bin/sh\nexit 7\n")
            kubectl.chmod(0o755)
            environment = os.environ.copy()
            environment["PATH"] = f"{temp_dir}{os.pathsep}{environment['PATH']}"
            result = subprocess.run(
                ["bash", str(WRAPPER), "rollout-recovery", "rollout-web"],
                cwd=CHECKER.parent, env=environment, text=True,
                capture_output=True, timeout=5,
            )
            report = json.loads(result.stdout)
            self.assertEqual(result.returncode, 3, result)
            self.assertEqual(report["state"], "capture_error")
            self.assertEqual(report["exit_code"], 3)
            self.assertEqual(result.stderr, "")

    def test_malformed_conditions_are_invalid(self):
        snapshot = {"kind": "Deployment", "metadata": {"generation": 1}, "spec": {"replicas": 1}, "status": {"observedGeneration": 1, "conditions": {"type": "Available"}}}
        result = self.run_checker(json.dumps(snapshot), "--json")
        self.assertEqual(result.returncode, 3, result)
        self.assertEqual(result.stdout, "")
        self.assertIn("status.conditions must be a list of objects", result.stderr)

    def test_malformed_condition_entries_are_invalid(self):
        for conditions in (None, [None], ["Available"], [1]):
            with self.subTest(conditions=conditions):
                snapshot = {
                    "kind": "Deployment",
                    "metadata": {"generation": 1},
                    "spec": {"replicas": 1},
                    "status": {"observedGeneration": 1, "conditions": conditions},
                }
                result = self.run_checker(json.dumps(snapshot), "--json")
                self.assertEqual(result.returncode, 3, result)
                self.assertEqual(result.stdout, "")
                self.assertIn("status.conditions must be a list of objects", result.stderr)

    def test_malformed_conditions_do_not_bypass_stale_generation(self):
        snapshot = {
            "kind": "Deployment",
            "metadata": {"generation": 2},
            "spec": {"replicas": 1},
            "status": {"observedGeneration": 1, "conditions": {"type": "Available"}},
        }
        result = self.run_checker(json.dumps(snapshot), "--json")
        self.assertEqual(result.returncode, 3, result)
        self.assertEqual(result.stdout, "")
        self.assertIn("status.conditions must be a list of objects", result.stderr)

    def test_malformed_revision_annotations_are_invalid(self):
        for annotations, error in (
            ([], "metadata.annotations must be an object"),
            ({"deployment.kubernetes.io/revision": 7}, "deployment.kubernetes.io/revision must be a string"),
        ):
            with self.subTest(annotations=annotations):
                snapshot = {
                    "kind": "Deployment",
                    "metadata": {"generation": 1, "annotations": annotations},
                    "spec": {"replicas": 0},
                    "status": {"observedGeneration": 1},
                }
                result = self.run_checker(json.dumps(snapshot), "--json")
                self.assertEqual(result.returncode, 3, result)
                self.assertEqual(result.stdout, "")
                self.assertIn(error, result.stderr)

    def test_replica_failure_detail_in_json(self):
        snapshot = {"kind": "Deployment", "metadata": {"generation": 3}, "spec": {"replicas": 1}, "status": {"observedGeneration": 3, "conditions": [{"type": "ReplicaFailure", "status": "True", "reason": "FailedCreate", "message": "quota exceeded", "lastUpdateTime": "2026-11-26T19:00:00Z", "lastTransitionTime": "2026-11-26T18:59:00Z"}]}}
        result = self.run_checker(json.dumps(snapshot), "--json")
        report = json.loads(result.stdout)
        self.assertEqual(result.returncode, 2, result)
        self.assertIn("FailedCreate", report["message"])
        self.assertEqual(report["details"]["conditions"][0]["reason"], "FailedCreate")
        self.assertEqual(report["details"]["conditions"][0]["message"], "quota exceeded")
        self.assertEqual(report["details"]["conditions"][0]["lastUpdateTime"], "2026-11-26T19:00:00Z")
        self.assertEqual(report["details"]["conditions"][0]["lastTransitionTime"], "2026-11-26T18:59:00Z")
        self.assertEqual(report["details"]["condition_summary"]["replica_failure_true"], 1)
        self.assertEqual(report["details"]["condition_summary"]["available_false"], 0)

    def test_unavailable_replica_detail_in_json(self):
        snapshot = {
            "kind": "Deployment",
            "metadata": {"generation": 3},
            "spec": {"replicas": 2},
            "status": {
                "observedGeneration": 3,
                "replicas": 2,
                "updatedReplicas": 2,
                "availableReplicas": 1,
                "unavailableReplicas": 1,
            },
        }
        result = self.run_checker(json.dumps(snapshot), "--json")
        report = json.loads(result.stdout)
        self.assertEqual(result.returncode, 1, result)
        self.assertEqual(report["state"], "waiting")
        self.assertEqual(report["details"]["unavailable_replicas"], 1)
        self.assertIn("1 unavailable replica to recover", report["message"])

    def test_expect_generation(self):
        snapshot = {"kind": "Deployment", "metadata": {"generation": 4}, "spec": {"replicas": 0}, "status": {"observedGeneration": 4}}
        for expected, code, state in ((4, 0, "complete"), (3, 1, "waiting")):
            with self.subTest(expected=expected):
                result = self.run_checker(json.dumps(snapshot), "--expect-generation", str(expected), "--json")
                report = json.loads(result.stdout)
                self.assertEqual(result.returncode, code, result)
                self.assertEqual(report["state"], state)

    def test_expect_observed_generation(self):
        snapshot = {
            "kind": "Deployment",
            "metadata": {"generation": 4},
            "spec": {"replicas": 0},
            "status": {"observedGeneration": 4},
        }
        for expected, code, state, detail in (
            (4, 0, "complete", "no action required"),
            (3, 6, "observed_generation_mismatch", "observed generation 4, expected 3"),
        ):
            with self.subTest(expected=expected):
                result = self.run_checker(json.dumps(snapshot), "--expect-observed-generation", str(expected), "--json")
                report = json.loads(result.stdout)
                self.assertEqual(result.returncode, code, result)
                self.assertEqual(report["state"], state)
                self.assertIn(detail, report["recommended_action"] if code == 0 else report["message"])

    def test_min_ready_replicas_guard(self):
        snapshot = {
            "kind": "Deployment",
            "metadata": {"generation": 4},
            "spec": {"replicas": 2},
            "status": {
                "observedGeneration": 4,
                "replicas": 2,
                "updatedReplicas": 2,
                "availableReplicas": 2,
                "readyReplicas": 1,
            },
        }
        for minimum, code, state, detail in (
            (1, 0, "complete", "rollout complete"),
            (2, 1, "waiting", "ready replicas 1, expected at least 2"),
        ):
            with self.subTest(minimum=minimum):
                result = self.run_checker(json.dumps(snapshot), "--min-ready-replicas", str(minimum), "--json")
                report = json.loads(result.stdout)
                self.assertEqual(result.returncode, code, result)
                self.assertEqual(report["state"], state)
                self.assertIn(detail, report["message"])
                self.assertEqual(report["details"]["verification"]["ready_guard_passed"], minimum <= 1)
                self.assertEqual(report["details"]["policy"]["min_ready_replicas"], minimum)
                self.assertIsNone(report["details"]["policy"]["max_generation_lag"])

        result = self.run_checker(json.dumps(snapshot), "--min-ready-replicas", "-1", "--json")
        self.assertEqual(result.returncode, 3, result)
        self.assertEqual(result.stdout, "")
        self.assertIn("must be nonnegative", result.stderr)

    def test_max_generation_lag_guard(self):
        snapshot = {
            "kind": "Deployment",
            "metadata": {"generation": 4},
            "spec": {"replicas": 1},
            "status": {"observedGeneration": 2, "replicas": 1, "updatedReplicas": 1, "availableReplicas": 1},
        }
        for maximum, code, state, detail in (
            (2, 1, "waiting", "latest generation"),
            (1, 6, "observed_generation_mismatch", "generation lag 2, expected at most 1"),
        ):
            with self.subTest(maximum=maximum):
                result = self.run_checker(json.dumps(snapshot), "--max-generation-lag", str(maximum), "--json")
                report = json.loads(result.stdout)
                self.assertEqual(result.returncode, code, result)
                self.assertEqual(report["state"], state)
                self.assertIn(detail, report["message"])
                self.assertEqual(report["details"]["verification"]["generation_lag_guard_passed"], maximum >= 2)
                self.assertEqual(report["details"]["policy"]["max_generation_lag"], maximum)
                self.assertIsNone(report["details"]["policy"]["min_ready_replicas"])

        result = self.run_checker(json.dumps(snapshot), "--max-generation-lag", "-1", "--json")
        self.assertEqual(result.returncode, 3, result)
        self.assertEqual(result.stdout, "")
        self.assertIn("must be nonnegative", result.stderr)

    def test_wrapper_propagates_max_generation_lag_guard(self):
        fixture = Path(__file__).with_name("fixtures") / "stale-generation.json"
        with tempfile.TemporaryDirectory() as temp_dir:
            kubectl = Path(temp_dir) / "kubectl"
            kubectl.write_text(f"#!/bin/sh\ncat {shlex.quote(str(fixture))}\n")
            kubectl.chmod(0o755)
            environment = os.environ.copy()
            environment["PATH"] = f"{temp_dir}{os.pathsep}{environment['PATH']}"
            result = subprocess.run(
                ["bash", str(WRAPPER), "rollout-recovery", "rollout-web", "web", "nginx:1.28-alpine", "8", "", "", "7", "", "0"],
                cwd=CHECKER.parent, env=environment, text=True,
                capture_output=True, timeout=5,
            )
            report = json.loads(result.stdout)
            self.assertEqual(result.returncode, 6, result)
            self.assertEqual(report["state"], "observed_generation_mismatch")
            self.assertIn("expected at most 0", report["message"])

    def test_max_unavailable_replicas_guard(self):
        snapshot = {
            "kind": "Deployment",
            "metadata": {"generation": 4},
            "spec": {"replicas": 2},
            "status": {
                "observedGeneration": 4,
                "replicas": 2,
                "updatedReplicas": 2,
                "availableReplicas": 1,
                "unavailableReplicas": 1,
            },
        }
        for maximum, passed, detail in (
            (1, True, "waiting for 1 unavailable replica to recover"),
            (0, False, "unavailable replicas 1, expected at most 0"),
        ):
            with self.subTest(maximum=maximum):
                result = self.run_checker(
                    json.dumps(snapshot), "--max-unavailable-replicas", str(maximum), "--json"
                )
                report = json.loads(result.stdout)
                self.assertEqual(result.returncode, 1, result)
                self.assertEqual(report["state"], "waiting")
                self.assertIn(detail, report["message"])
                self.assertEqual(report["details"]["verification"]["unavailable_guard_passed"], passed)
                self.assertEqual(report["details"]["policy"]["max_unavailable_replicas"], maximum)
                self.assertEqual(
                    report["details"]["policy_breaches"],
                    [] if passed else ["max_unavailable_replicas"],
                )

        result = self.run_checker(json.dumps(snapshot), "--max-unavailable-replicas", "-1", "--json")
        self.assertEqual(result.returncode, 3, result)
        self.assertEqual(result.stdout, "")
        self.assertIn("must be nonnegative", result.stderr)

    def test_wrapper_propagates_min_ready_replicas_guard(self):
        fixture = Path(__file__).with_name("fixtures") / "rollback-verified.json"
        with tempfile.TemporaryDirectory() as temp_dir:
            kubectl = Path(temp_dir) / "kubectl"
            kubectl.write_text(f"#!/bin/sh\ncat {shlex.quote(str(fixture))}\n")
            kubectl.chmod(0o755)
            environment = os.environ.copy()
            environment["PATH"] = f"{temp_dir}{os.pathsep}{environment['PATH']}"
            result = subprocess.run(
                ["bash", str(WRAPPER), "rollout-recovery", "rollout-web", "web", "nginx:1.28-alpine", "4", "7", "", "4", "2"],
                cwd=CHECKER.parent, env=environment, text=True,
                capture_output=True, timeout=5,
            )
            report = json.loads(result.stdout)
            self.assertEqual(result.returncode, 1, result)
            self.assertEqual(report["state"], "waiting")
            self.assertIn("expected at least 2", report["message"])

    def test_wrapper_propagates_max_unavailable_replicas_guard(self):
        fixture = Path(__file__).with_name("fixtures") / "waiting-unavailable.json"
        with tempfile.TemporaryDirectory() as temp_dir:
            kubectl = Path(temp_dir) / "kubectl"
            kubectl.write_text(f"#!/bin/sh\ncat {shlex.quote(str(fixture))}\n")
            kubectl.chmod(0o755)
            environment = os.environ.copy()
            environment["PATH"] = f"{temp_dir}{os.pathsep}{environment['PATH']}"
            result = subprocess.run(
                ["bash", str(WRAPPER), "rollout-recovery", "rollout-web", "web", "nginx:1.28-alpine", "9", "", "", "", "", "", "0"],
                cwd=CHECKER.parent, env=environment, text=True,
                capture_output=True, timeout=5,
            )
            report = json.loads(result.stdout)
            self.assertEqual(result.returncode, 1, result)
            self.assertEqual(report["state"], "waiting")
            self.assertIn("expected at most 0", report["message"])
            self.assertFalse(report["details"]["verification"]["unavailable_guard_passed"])

    def test_verify_rollback_revision(self):
        snapshot = {
            "kind": "Deployment",
            "metadata": {
                "generation": 4,
                "annotations": {"deployment.kubernetes.io/revision": "7"},
            },
            "spec": {"replicas": 0},
            "status": {"observedGeneration": 4},
        }
        for expected, code, state, detail in (
            ("7", 0, "complete", "no action required"),
            ("6", 5, "revision_mismatch", "deployment revision 7, expected 6"),
        ):
            with self.subTest(expected=expected):
                result = self.run_checker(json.dumps(snapshot), "--expect-revision", expected, "--json")
                report = json.loads(result.stdout)
                self.assertEqual(result.returncode, code, result)
                self.assertEqual(report["state"], state)
                self.assertEqual(report["exit_code"], code)
                self.assertEqual(report["details"]["deployment_revision"], "7")
                self.assertIn(detail, report["recommended_action"] if code == 0 else report["message"])
        
    def test_verify_rollback_image(self):
        snapshot = {
            "kind": "Deployment",
            "metadata": {"generation": 4},
            "spec": {
                "replicas": 1,
                "template": {"spec": {"containers": [
                    {"name": "metrics", "image": "metrics:v1"},
                    {"name": "web", "image": "web:v1"},
                ]}},
            },
            "status": {
                "observedGeneration": 4,
                "replicas": 1,
                "updatedReplicas": 1,
                "availableReplicas": 1,
            },
        }
        for name, image, code, state, detail in (
            ("web", "web:v1", 0, "complete", "rollout complete"),
            ("web", "web:v2", 4, "image_mismatch", "uses web:v1, expected web:v2"),
            ("worker", "web:v1", 4, "image_mismatch", "container worker is missing"),
        ):
            with self.subTest(name=name, image=image):
                result = self.run_checker(
                    json.dumps(snapshot), "--expect-image", name, image, "--json"
                )
                report = json.loads(result.stdout)
                self.assertEqual(result.returncode, code, result)
                self.assertEqual(report["exit_code"], code)
                self.assertEqual(report["state"], state)
                self.assertIsInstance(report["recommended_action"], str)
                self.assertIn(detail, report["message"])
                self.assertEqual(result.stderr, "")

        snapshot["status"]["availableReplicas"] = 0
        result = self.run_checker(
            json.dumps(snapshot), "--expect-image", "web", "web:v2", "--json"
        )
        self.assertEqual(result.returncode, 1, result)
        self.assertEqual(json.loads(result.stdout)["state"], "waiting")

    def test_json_contract(self):
        snapshot = {
            "kind": "Deployment",
            "metadata": {"generation": 2},
            "spec": {"replicas": 1},
        }
        for status, code, state in (
            ({}, 1, "waiting"),
            ({"observedGeneration": 2, "replicas": 1,
              "updatedReplicas": 1, "availableReplicas": 1}, 0, "complete"),
            ({"observedGeneration": 2, "conditions": [
                {"type": "Progressing", "status": "False",
                 "reason": "ProgressDeadlineExceeded"},
            ]}, 2, "stalled"),
        ):
            with self.subTest(state=state):
                result = self.run_checker(json.dumps(dict(snapshot, status=status)), "--json")
                self.assertEqual(result.returncode, code, result)
                self.assertEqual(result.stderr, "")
                report = json.loads(result.stdout)
                self.assertEqual(report["schema_version"], 1)
                self.assertEqual(report["state"], state)
                self.assertEqual(report["severity"], {0: "info", 1: "warning", 2: "critical"}[code])
                self.assertEqual(report["exit_code"], code)
                self.assertIsInstance(report["message"], str)
                actions = {
                    0: "no action required; rollout is complete",
                    1: "continue monitoring until the expected replicas are available",
                    2: "inspect Pod events and initiate rollback or remediation",
                }
                self.assertEqual(report["recommended_action"], actions[code])
                self.assertIn("details", report)
                self.assertIsInstance(report["details"]["conditions"], list)
                self.assertEqual(report["details"]["desired_replicas"], 1)
                self.assertEqual(report["details"]["deployment_generation"], 2)
                self.assertEqual(report["details"]["observed_generation"], status.get("observedGeneration", 0))
                self.assertEqual(report["details"]["generation_lag"], 2 - status.get("observedGeneration", 0))
                self.assertEqual(report["details"]["unavailable_replicas"], status.get("unavailableReplicas", 0))
                expected_ready = status.get("readyReplicas", status.get("availableReplicas", 0))
                self.assertEqual(report["details"]["ready_ratio"], min(expected_ready / 1, 1.0))
                verification = report["details"]["verification"]
                self.assertEqual(verification["generation_converged"], status.get("observedGeneration", 0) == 2)
                self.assertEqual(verification["replica_counts_converged"], all(status.get(field, 0) == 1 for field in ("updatedReplicas", "replicas", "availableReplicas")))
                conditions = status.get("conditions", [])
                self.assertEqual(verification["availability_condition_clear"], not any(
                    condition.get("type") == "Available" and condition.get("status") == "False"
                    for condition in conditions
                ))
                self.assertEqual(verification["failure_conditions_clear"], not any(
                    (condition.get("type") == "ReplicaFailure" and condition.get("status") == "True")
                    or (condition.get("type") == "Progressing" and condition.get("status") == "False" and condition.get("reason") == "ProgressDeadlineExceeded")
                    for condition in conditions
                ))
                self.assertIsNone(verification["image_guard_passed"])
                self.assertIsNone(verification["revision_guard_passed"])
                self.assertIsNone(verification["ready_guard_passed"])
                self.assertIsNone(verification["generation_lag_guard_passed"])
                self.assertIsNone(verification["unavailable_guard_passed"])
                self.assertEqual(report["details"]["policy"], {
                    "min_ready_replicas": None,
                    "max_generation_lag": None,
                    "max_unavailable_replicas": None,
                })
                self.assertEqual(report["details"]["policy_breaches"], [])
                self.assertEqual(report["details"]["container_images"], {})
                fingerprint = report["details"]["snapshot_sha256"]
                self.assertEqual(len(fingerprint), 64)
                self.assertTrue(all(character in "0123456789abcdef" for character in fingerprint))
                summary = report["details"]["condition_summary"]
                self.assertEqual(summary["available_false"], sum(
                    condition.get("type") == "Available" and condition.get("status") == "False"
                    for condition in status.get("conditions", [])
                ))

        malformed = self.run_checker("{", "--json")
        self.assertEqual(malformed.returncode, 3)
        self.assertEqual(malformed.stdout, "")
        self.assertIn("invalid Deployment snapshot", malformed.stderr)

    def test_severity_routing_contract(self):
        cases = (
            ("healthy.json", (), 0, "info"),
            ("stalled-replica-failure.json", (), 2, "critical"),
            ("stale-generation.json", ("--expect-observed-generation", "6"), 6, "warning"),
            ("rollback-verified.json", ("--expect-image", "web", "nginx:wrong"), 4, "critical"),
            ("rollback-verified.json", ("--expect-revision", "6"), 5, "critical"),
        )
        for filename, args, code, severity in cases:
            with self.subTest(filename=filename, args=args):
                fixture = Path(__file__).with_name("fixtures") / filename
                result = self.run_checker(fixture.read_text(), "--json", *args)
                report = json.loads(result.stdout)
                self.assertEqual(result.returncode, code, result)
                self.assertEqual(report["severity"], severity)
                if code == 4:
                    self.assertEqual(report["details"]["policy_breaches"], ["expected_image"])
                if code == 5:
                    self.assertEqual(report["details"]["policy_breaches"], ["expected_revision"])

    def test_report_schema_contract(self):
        schema = json.loads(Path(__file__).with_name("report.schema.json").read_text())
        self.assertEqual(schema["$schema"], "https://json-schema.org/draft/2020-12/schema")
        self.assertEqual(schema["properties"]["schema_version"], {"const": 1})
        fixture = Path(__file__).with_name("fixtures") / "rollback-verified.json"
        result = self.run_checker(
            fixture.read_text(), "--json", "--expect-image", "web", "nginx:1.28-alpine", "--expect-revision", "7"
        )
        report = json.loads(result.stdout)
        self.assertEqual(result.returncode, 0, result)
        self.assertTrue(set(schema["required"]) <= set(report))
        self.assertTrue(set(schema["properties"]["details"]["required"]) <= set(report["details"]))

    def test_alert_rules_contract(self):
        rules = Path(__file__).with_name("observability") / "rollout-alerts.yaml"
        content = rules.read_text()
        for alert in (
            "RolloutRecoveryCritical",
            "RolloutControllerConvergenceBreached",
            "RolloutUnavailableBudgetBreached",
            "RolloutReadinessBudgetBreached",
        ):
            self.assertIn(f"      - alert: {alert}", content)
        for expression in (
            'rollout_severity_info{severity="critical"} == 1',
            "rollout_generation_lag_guard_passed == 0",
            "rollout_unavailable_guard_passed == 0",
            "rollout_ready_guard_passed == 0",
        ):
            self.assertIn(f"        expr: {expression}", content)

    def test_evidence_comparison_contract(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            before = Path(temp_dir) / "before.json"
            after = Path(temp_dir) / "after.json"
            before_result = self.run_checker(
                (Path(__file__).with_name("fixtures") / "stalled-replica-failure.json").read_text(), "--json"
            )
            after_result = self.run_checker(
                (Path(__file__).with_name("fixtures") / "rollback-verified.json").read_text(),
                "--json", "--expect-image", "web", "nginx:1.28-alpine", "--expect-revision", "7",
            )
            before.write_text(before_result.stdout)
            after.write_text(after_result.stdout)
            result = subprocess.run(
                [sys.executable, str(COMPARATOR), str(before), str(after)],
                text=True, capture_output=True, timeout=5,
            )
            comparison = json.loads(result.stdout)
            self.assertEqual(result.returncode, 0, result)
            self.assertEqual(comparison["schema_version"], 1)
            self.assertTrue(comparison["snapshot_changed"])
            self.assertEqual(comparison["state_transition"], {"from": "stalled", "to": "complete"})
            self.assertEqual(comparison["severity_transition"], {"from": "critical", "to": "info"})
            self.assertTrue(comparison["recovered"])

            comparison_path = Path(temp_dir) / "comparison.json"
            comparison_path.write_text(json.dumps(comparison))
            valid = subprocess.run(
                [sys.executable, str(COMPARISON_VALIDATOR), str(comparison_path)],
                text=True, capture_output=True, timeout=5,
            )
            self.assertEqual(valid.returncode, 0, valid)
            self.assertIn("recovery comparison contract -> valid", valid.stdout)

            handoff_path = Path(temp_dir) / "handoff.md"
            rendered = subprocess.run(
                [sys.executable, str(HANDOFF_RENDERER), str(before), str(after), str(comparison_path), str(handoff_path)],
                text=True, capture_output=True, timeout=5,
            )
            self.assertEqual(rendered.returncode, 0, rendered)
            handoff = handoff_path.read_text()
            self.assertIn("# Rollout recovery handoff", handoff)
            self.assertIn("**Result:** recovered", handoff)
            self.assertIn("**State:** `stalled` → `complete`", handoff)
            self.assertIn("**Recommended action:** no action required; rollout is complete", handoff)
            self.assertIn("**Controller message:** rollout complete", handoff)

            tampered_after = Path(temp_dir) / "tampered-after.json"
            tampered = json.loads(after.read_text())
            tampered["details"]["snapshot_sha256"] = "0" * 64
            tampered_after.write_text(json.dumps(tampered))
            rejected = subprocess.run(
                [sys.executable, str(HANDOFF_RENDERER), str(before), str(tampered_after), str(comparison_path), str(handoff_path)],
                text=True, capture_output=True, timeout=5,
            )
            self.assertEqual(rejected.returncode, 2, rejected)
            self.assertIn("after snapshot fingerprint", rejected.stderr)

            comparison["snapshot_changed"] = False
            invalid_contract = Path(temp_dir) / "invalid-comparison.json"
            invalid_contract.write_text(json.dumps(comparison))
            invalid = subprocess.run(
                [sys.executable, str(COMPARISON_VALIDATOR), str(invalid_contract)],
                text=True, capture_output=True, timeout=5,
            )
            self.assertEqual(invalid.returncode, 2, invalid)
            self.assertIn("snapshot_changed", invalid.stderr)

            before.write_text("{}")
            invalid = subprocess.run(
                [sys.executable, str(COMPARATOR), str(before), str(after)],
                text=True, capture_output=True, timeout=5,
            )
            self.assertEqual(invalid.returncode, 2, invalid)
            self.assertIn("invalid rollout report", invalid.stderr)

    def test_recovery_comparison_schema_contract(self):
        schema = json.loads(Path(__file__).with_name("recovery-comparison.schema.json").read_text())
        self.assertEqual(schema["$schema"], "https://json-schema.org/draft/2020-12/schema")
        self.assertEqual(schema["properties"]["schema_version"], {"const": 1})
        self.assertTrue(set(schema["required"]) >= {"before_snapshot_sha256", "after_snapshot_sha256", "recovered"})
        self.assertTrue(schema["additionalProperties"] is False)

    def test_workflow_publishes_recovery_evidence(self):
        workflow = Path(__file__).with_name(".github") / "workflows" / "test.yml"
        content = workflow.read_text()
        self.assertIn("python3 compare_rollout_evidence.py", content)
        self.assertIn("python3 validate_recovery_comparison.py", content)
        self.assertIn("python3 render_recovery_handoff.py", content)
        self.assertIn("GITHUB_STEP_SUMMARY", content)
        self.assertIn("actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02", content)
        self.assertIn("name: rollout-evidence-comparison", content)

    def test_metrics_contract(self):
        snapshot = {
            "kind": "Deployment",
            "metadata": {"generation": 4},
            "spec": {"replicas": 2},
            "status": {
                "observedGeneration": 4,
                "replicas": 2,
                "updatedReplicas": 2,
                "availableReplicas": 2,
                "readyReplicas": 1,
                "unavailableReplicas": 0,
            },
        }
        result = self.run_checker(json.dumps(snapshot), "--metrics")
        self.assertEqual(result.returncode, 0, result)
        self.assertEqual(result.stderr, "")
        self.assertIn("rollout_report_schema_version 1", result.stdout)
        self.assertIn("rollout_state_code 0", result.stdout)
        self.assertIn('rollout_state_info{state="complete"} 1', result.stdout)
        self.assertIn('rollout_severity_info{severity="info"} 1', result.stdout)
        self.assertIn("rollout_generation_lag 0", result.stdout)
        self.assertIn("rollout_desired_replicas 2", result.stdout)
        self.assertIn("rollout_available_replicas 2", result.stdout)
        self.assertIn("rollout_ready_replicas 1", result.stdout)
        self.assertIn("rollout_ready_ratio 0.5", result.stdout)
        self.assertIn("rollout_ready_gap 1", result.stdout)
        self.assertIn("rollout_ready_guard_passed -1", result.stdout)
        self.assertIn("rollout_generation_lag_guard_passed -1", result.stdout)
        self.assertIn("rollout_max_unavailable_replicas -1", result.stdout)
        self.assertIn("rollout_unavailable_guard_passed -1", result.stdout)
        self.assertIn("# HELP rollout_ready_gap Desired replicas minus Ready replicas, clamped at zero.", result.stdout)
        self.assertIn("rollout_available_condition_false 0", result.stdout)
        self.assertIn("rollout_replica_failure_true 0", result.stdout)
        self.assertIn("rollout_progress_deadline_exceeded 0", result.stdout)
        self.assertIn("rollout_unavailable_replicas 0", result.stdout)

    def test_metrics_policy_contract(self):
        snapshot = {
            "kind": "Deployment",
            "metadata": {"generation": 4},
            "spec": {"replicas": 2},
            "status": {
                "observedGeneration": 3,
                "replicas": 2,
                "updatedReplicas": 2,
                "availableReplicas": 2,
                "readyReplicas": 1,
            },
        }
        result = self.run_checker(
            json.dumps(snapshot), "--metrics", "--min-ready-replicas", "2", "--max-generation-lag", "0"
        )
        self.assertEqual(result.returncode, 6, result)
        self.assertIn("rollout_min_ready_replicas 2", result.stdout)
        self.assertIn("rollout_ready_guard_passed 0", result.stdout)
        self.assertIn("rollout_max_generation_lag 0", result.stdout)
        self.assertIn("rollout_generation_lag_guard_passed 0", result.stdout)

    def test_metrics_condition_summary_contract(self):
        snapshot = {
            "kind": "Deployment",
            "metadata": {"generation": 3},
            "spec": {"replicas": 1},
            "status": {
                "observedGeneration": 3,
                "conditions": [
                    {"type": "Progressing", "status": "False", "reason": "ProgressDeadlineExceeded"},
                    {"type": "ReplicaFailure", "status": "True", "reason": "FailedCreate"},
                    {"type": "Available", "status": "False"},
                ],
            },
        }
        result = self.run_checker(json.dumps(snapshot), "--metrics")
        self.assertEqual(result.returncode, 2, result)
        self.assertIn("rollout_available_condition_false 1", result.stdout)
        self.assertIn("rollout_replica_failure_true 1", result.stdout)
        self.assertIn("rollout_progress_deadline_exceeded 1", result.stdout)

    def test_ready_replica_detail_and_backward_compatibility(self):
        snapshot = {
            "kind": "Deployment",
            "metadata": {"generation": 4},
            "spec": {"replicas": 2},
            "status": {
                "observedGeneration": 4,
                "replicas": 2,
                "updatedReplicas": 2,
                "availableReplicas": 2,
                "readyReplicas": 1,
            },
        }
        result = self.run_checker(json.dumps(snapshot), "--json")
        self.assertEqual(result.returncode, 0, result)
        report = json.loads(result.stdout)
        self.assertEqual(report["details"]["ready_replicas"], 1)
        self.assertEqual(report["details"]["ready_gap"], 1)

        legacy = dict(snapshot)
        legacy["status"] = {key: value for key, value in snapshot["status"].items() if key != "readyReplicas"}
        result = self.run_checker(json.dumps(legacy), "--json")
        self.assertEqual(result.returncode, 0, result)
        report = json.loads(result.stdout)
        self.assertEqual(report["details"]["ready_replicas"], 2)
        self.assertEqual(report["details"]["ready_gap"], 0)

    def test_invalid_ready_replica_count(self):
        snapshot = {
            "kind": "Deployment",
            "metadata": {"generation": 2},
            "spec": {"replicas": 1},
            "status": {"observedGeneration": 2, "readyReplicas": "1"},
        }
        result = self.run_checker(json.dumps(snapshot), "--json")
        self.assertEqual(result.returncode, 3, result)
        self.assertEqual(result.stdout, "")
        self.assertIn("status.readyReplicas", result.stderr)

    def test_observed_generation_cannot_exceed_metadata_generation(self):
        snapshot = {
            "kind": "Deployment",
            "metadata": {"generation": 2},
            "spec": {"replicas": 1},
            "status": {"observedGeneration": 3},
        }
        result = self.run_checker(json.dumps(snapshot), "--json")
        self.assertEqual(result.returncode, 3, result)
        self.assertEqual(result.stdout, "")
        self.assertIn("status.observedGeneration cannot exceed metadata.generation", result.stderr)

    def test_invalid_counters(self):
        fields = {
            "metadata": {"generation": 2},
            "spec": {"replicas": 1},
            "status": {"observedGeneration": 2, "updatedReplicas": 1,
                       "replicas": 1, "availableReplicas": 1},
        }
        for section, values in fields.items():
            for field in values:
                for invalid in (True, 1.0, -1, "1", None):
                    with self.subTest(section=section, field=field, value=invalid):
                        snapshot = {name: dict(data) for name, data in fields.items()}
                        snapshot["kind"] = "Deployment"
                        snapshot[section][field] = invalid
                        result = self.run_checker(json.dumps(snapshot), "--json")
                        self.assertEqual(result.returncode, 3, result)
                        self.assertEqual(result.stdout, "")
                        self.assertIn(f"{section}.{field}", result.stderr)

    def test_scale_to_zero(self):
        snapshot = {
            "kind": "Deployment",
            "metadata": {"generation": 2},
            "spec": {"replicas": 0},
            "status": {"observedGeneration": 2},
        }
        result = self.run_checker(json.dumps(snapshot), "--json")
        self.assertEqual(result.returncode, 0, result)
        report = json.loads(result.stdout)
        self.assertEqual(report["state"], "complete")
        self.assertEqual(report["details"]["ready_ratio"], 1.0)








