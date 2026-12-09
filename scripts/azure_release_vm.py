"""Azure 内的发布入口，只依赖系统 Python。"""

import hashlib
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

TOKEN_VARIABLE = "BOOKFINDER_ARTIFACT_TOKEN"
MAX_ARCHIVE_BYTES = 60 * 1024**2
MAX_BUNDLE_BYTES = 50 * 1024**2


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def valid_repository(name):
    return bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+", name)) and (
        name.rsplit("/", 1)[-1] not in {".", ".."}
    )


def download_artifact(repository, artifact_id, token, opener):
    if not valid_repository(repository) or not isinstance(artifact_id, int) or artifact_id < 1:
        raise ValueError("invalid GitHub artifact reference")
    api = f"https://api.github.com/repos/{repository}/actions/artifacts/{artifact_id}/zip"
    request = urllib.request.Request(
        api,
        headers={"Accept": "application/vnd.github+json", "Authorization": "Bearer " + token},
    )
    try:
        with opener.open(request, timeout=15):
            raise ValueError("GitHub artifact response did not redirect")
    except urllib.error.HTTPError as exc:
        with exc:
            if exc.code != 302:
                raise
            address = exc.headers.get("Location", "")
    redirect = urllib.parse.urlsplit(address)
    host = redirect.hostname or ""
    if (
        redirect.scheme != "https"
        or redirect.username is not None
        or redirect.password is not None
        or redirect.port not in (None, 443)
        or not host.endswith((".blob.core.windows.net", ".actions.githubusercontent.com"))
    ):
        raise ValueError("unexpected GitHub artifact storage URL")
    # 签名链接已经授权，不把 GitHub 令牌带给文件存储。
    with opener.open(address, timeout=30) as response:
        payload = response.read(MAX_ARCHIVE_BYTES + 1)
    if len(payload) > MAX_ARCHIVE_BYTES:
        raise ValueError("GitHub artifact archive too large")
    return payload


def write_artifact(payload, targets):
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        for target, expected_sha, maximum in targets:
            matches = [entry for entry in archive.infolist() if entry.filename == target.name]
            if len(matches) != 1 or matches[0].file_size > maximum:
                raise ValueError("invalid release archive member")
            with archive.open(matches[0]) as source:
                data = source.read(maximum + 1)
            if len(data) > maximum or hashlib.sha256(data).hexdigest() != expected_sha:
                raise ValueError("release artifact integrity check failed")
            target.write_bytes(data)


def run_release(packet):
    token = os.environ.pop(TOKEN_VARIABLE)
    opener = urllib.request.build_opener(NoRedirect())
    for attempt in range(3):
        try:
            payload = download_artifact(packet["repository"], packet["artifact_id"], token, opener)
            break
        except urllib.error.HTTPError as exc:
            if attempt == 2 or exc.code in {401, 403, 404, 410}:
                print(f"BOOKFINDER_ARTIFACT_HTTP={exc.code}", flush=True)
                raise RuntimeError(f"GitHub artifact download HTTP {exc.code}") from None
        except OSError:
            if attempt == 2:
                raise RuntimeError("GitHub artifact download connection failed") from None
        time.sleep(2**attempt)
    del token

    parent = Path("/var/lib/bookfinder-deploy")
    if parent.is_symlink():
        raise ValueError("invalid staging directory")
    parent.mkdir(mode=0o700, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="release-", dir=parent) as directory:
        root = Path(directory)
        bundle = root / packet["bundle_name"]
        controller = root / "deploy.py"
        write_artifact(
            payload,
            (
                (bundle, packet["bundle_sha"], MAX_BUNDLE_BYTES),
                (controller, packet["controller_sha"], 1024**2),
            ),
        )
        spec = importlib.util.spec_from_file_location("release_control", controller)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        manifest, _ = module.read_bundle(bundle, packet["bundle_sha"])
        if (manifest["git"]["commit"], manifest["release_id"]) != (
            packet["commit"],
            packet["release_id"],
        ):
            raise ValueError("release artifact identity mismatch")
        operation = packet["operation"]
        if operation == "verify":
            subprocess.run(["systemctl", "is-active", "--quiet", "bookfinder-worker"], check=True)
            command = [sys.executable, str(controller), "status"]
        else:
            target = Path("/usr/local/lib/bookfinder-deploy/deploy.py")
            module.atomic_write(target, controller.read_bytes(), 0o700)
            arguments = (
                ["install", str(bundle), "--sha256", packet["bundle_sha"]]
                if operation == "deploy"
                else [operation]
            )
            command = [sys.executable, str(target), *arguments]
        result = subprocess.run(command, capture_output=True, text=True, timeout=3380)
        if result.returncode:
            print("BOOKFINDER_CONTROLLER_FAILED", flush=True)
            raise SystemExit(result.returncode)
        proof = {
            "status": "ok",
            "operation": operation,
            "commit": packet["commit"],
            "release_id": packet["release_id"],
            "deployment": json.loads(result.stdout),
            "production_changed": operation != "verify",
        }
    print("BOOKFINDER_RELEASE_RESULT=" + json.dumps(proof), flush=True)
