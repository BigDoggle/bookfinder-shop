"""防止把 Azure 控制面成功或不确定的传输结果误判为发布成功。"""

import hashlib
import io
import json
import sys
import tempfile
import unittest
import urllib.error
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from azure_api import AzureError  # noqa: E402
from azure_release_vm import download_artifact, write_artifact  # noqa: E402
from configure_actions import federated_subject  # noqa: E402
from lock_dependencies import build_digest  # noqa: E402
from publish_azure import MARKER, execution_result, publish, remote_script  # noqa: E402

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
    def test_artifact_token_is_sent_only_to_the_github_api(self):
        class Opener:
            def open(self, value, timeout):
                if isinstance(value, str):
                    self_assert.assertEqual(value, location)
                    return io.BytesIO(b"archive")
                self_assert.assertEqual(value.get_header("Authorization"), "Bearer sample-token")
                self_assert.assertEqual(
                    value.full_url,
                    "https://api.github.com/repos/owner/repo/actions/artifacts/12/zip",
                )
                raise urllib.error.HTTPError(
                    value.full_url, 302, "redirect", {"Location": location}, io.BytesIO()
                )

        self_assert = self
        location = "https://actionsdata.blob.core.windows.net/artifact?signature=sample"
        self.assertEqual(download_artifact("owner/repo", 12, "sample-token", Opener()), b"archive")
        location = "http://actionsdata.blob.core.windows.net/artifact"
        with self.assertRaises(ValueError):
            download_artifact("owner/repo", 12, "sample-token", Opener())

    def test_vm_uses_only_the_named_hashed_files_in_the_archive(self):
        payload = io.BytesIO()
        with zipfile.ZipFile(payload, "w") as archive:
            archive.writestr("release.tar.gz", b"bundle")
            archive.writestr("../ignore", b"ignored")
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "release.tar.gz"
            digest = hashlib.sha256(b"bundle").hexdigest()
            with self.assertRaises(ValueError):
                write_artifact(payload.getvalue(), [(target, "bad-digest", 50)])
            self.assertFalse(target.exists())
            write_artifact(payload.getvalue(), [(target, digest, 50)])
            self.assertEqual(target.read_bytes(), b"bundle")
            self.assertEqual(list(Path(directory).iterdir()), [target])

    def test_publish_sends_token_in_protected_parameters_only(self):
        requests = []

        class API:
            def optional(self, path):
                return result() if "instanceView" in path else None

            def request(self, method, path, body=None):
                if method == "PUT":
                    requests.append(body)

        command = remote_script({"repository": "owner/repo", "artifact_id": 12})
        publish(
            API(),
            "/vm",
            "region",
            "unique",
            command,
            "verify",
            COMMIT,
            "version-a",
            artifact_token="secret-sample",
        )
        properties = requests[0]["properties"]
        self.assertNotIn("secret-sample", properties["source"]["script"])
        self.assertEqual(
            properties["protectedParameters"],
            [
                {"name": "BOOKFINDER_ARTIFACT_TOKEN", "value": "secret-sample"},
            ],
        )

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
