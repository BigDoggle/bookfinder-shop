"""防止把 Azure 控制面成功或不确定的传输结果误判为发布成功。"""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from azure_api import AzureError  # noqa: E402
from configure_actions import federated_subject  # noqa: E402
from lock_dependencies import build_digest  # noqa: E402
from publish_azure import MARKER, execution_result, publish  # noqa: E402

COMMIT = "a" * 40
PROOF = {"status": "ok", "operation": "verify", "commit": COMMIT, "release_id": "version-a"}


def result(state="Succeeded", code=0, proof=PROOF):
    return {
        "properties": {
            "provisioningState": "Succeeded",
            "instanceView": {
                "executionState": state,
                "exitCode": code,
                "output": MARKER + json.dumps(proof) if proof is not None else "no result",
            },
        }
    }


class ActionsTests(unittest.TestCase):
    def test_build_lock_fingerprint_ignores_platform_line_endings(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = root / "requirements/build.in"
            path.parent.mkdir()
            path.write_bytes(b"build==1.3.0\r\nwheel==0.45.1\r\n")
            windows = build_digest(root)
            path.write_bytes(b"build==1.3.0\nwheel==0.45.1\n")
            self.assertEqual(build_digest(root), windows)
            path.write_bytes(b"build==1.4.0\nwheel==0.45.1\n")
            self.assertNotEqual(build_digest(root), windows)

    def test_subject_uses_actual_immutable_or_classic_prefix(self):
        for prefix in ["repo:owner@123/project@456", "repo:owner/project"]:
            with self.subTest(prefix=prefix):
                self.assertEqual(
                    federated_subject({"use_default": True, "sub_claim_prefix": prefix}, "main"),
                    prefix + ":ref:refs/heads/main",
                )

    def test_unknown_oidc_settings_are_not_guessed(self):
        for settings in [{"use_default": False}, {"use_default": True}]:
            with self.assertRaises(ValueError):
                federated_subject(settings, "main")

    def test_provisioning_success_is_not_execution_success(self):
        self.assertIsNone(
            execution_result(
                {"properties": {"provisioningState": "Succeeded"}}, "verify", COMMIT, "version-a"
            )
        )
        self.assertIsNone(execution_result(result(state="Running"), "verify", COMMIT, "version-a"))

    def test_exit_code_and_proof_are_both_required(self):
        for value in [
            result(code=1),
            result(proof=None),
            result(proof=PROOF | {"commit": "b" * 40}),
            result(proof=PROOF | {"operation": "deploy"}),
            result(proof=PROOF | {"release_id": "other"}),
        ]:
            with self.subTest(value=value), self.assertRaises(RuntimeError):
                execution_result(value, "verify", COMMIT, "version-a")
        self.assertEqual(execution_result(result(), "verify", COMMIT, "version-a"), PROOF)

    def test_unknown_put_result_is_queried_without_resubmission(self):
        class API:
            puts, deletes, reads = 0, 0, 0

            def optional(self, path):
                self.reads += 1
                return None if self.reads == 1 else result()

            def request(self, method, path, body=None):
                if method == "PUT":
                    self.puts += 1
                    raise AzureError(0, "NETWORK_RESULT_UNKNOWN")
                if method == "DELETE":
                    self.deletes += 1

        api = API()
        self.assertEqual(
            publish(
                api,
                "/vm",
                "region",
                "unique",
                "script",
                "verify",
                COMMIT,
                "version-a",
                pause=lambda _: None,
            ),
            PROOF,
        )
        self.assertEqual(api.puts, 1)
        self.assertEqual(api.deletes, 1)

    def test_existing_command_is_never_overwritten(self):
        class API:
            def optional(self, path):
                return result(state="Running")

            def request(self, *args):
                raise AssertionError("must not overwrite an existing execution")

        with self.assertRaises(RuntimeError):
            publish(API(), "/vm", "region", "existing", "script", "verify", COMMIT, "version-a")

    def test_failed_execution_is_kept_for_diagnosis(self):
        class API:
            reads = 0

            def optional(self, path):
                self.reads += 1
                return None if self.reads == 1 else result(state="Failed", code=1)

            def request(self, method, *args):
                if method == "DELETE":
                    raise AssertionError("must retain failed command")

        with self.assertRaises(RuntimeError):
            publish(API(), "/vm", "region", "failed", "script", "verify", COMMIT, "version-a")
