"""用 OIDC 登录后的 Azure CLI 会话向单台 VM 发布，不依赖 SSH 或存储账号。"""

import argparse
import base64
import hashlib
import importlib.util
import json
import os
import re
import sys
import time
from pathlib import Path
from uuid import uuid4

from azure_api import AzureAPI, AzureError

MARKER = "BOOKFINDER_RELEASE_RESULT="
API_VERSION = "2024-07-01"
CHUNK_BYTES = 2 * 1024**2
MAX_REQUEST_BYTES = 4 * 1024**2


def validate_artifact(directory, bundle_sha, controller_sha, commit):
    if not re.fullmatch(r"[a-f0-9]{40}", commit):
        raise ValueError("发布必须对应完整的 Git 提交号")
    bundles = list(directory.glob("*.tar.gz"))
    if len(bundles) != 1:
        raise ValueError("发布产物必须包含且仅包含一个发布包")
    controller = directory / "deploy.py"
    if hashlib.sha256(controller.read_bytes()).hexdigest() != controller_sha:
        raise ValueError("发布控制器校验失败")
    spec = importlib.util.spec_from_file_location("artifact_deploy", controller)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    manifest, _ = module.read_bundle(bundles[0], bundle_sha)
    if manifest["git"]["commit"] != commit:
        raise ValueError("产物与选定的 Git 提交不一致")
    return manifest, bundles[0], controller


def python_script(program, packet):
    return (
        "#!/bin/sh\nset -eu\numask 077\npython3 - <<'BOOKFINDER_PY'\n"
        f"packet = {packet!r}\n" + program + "\nBOOKFINDER_PY\n"
    )


# 所有分段命令使用同一个私有目录，执行命令负责完整校验和清理。
STAGING = """
import re
from pathlib import Path
if not re.fullmatch(r'[A-Za-z0-9-]{1,45}', packet['run_key']):
    raise RuntimeError('invalid release key')
parent = Path('/var/lib/bookfinder-deploy')
if parent.is_symlink(): raise RuntimeError('invalid staging directory')
parent.mkdir(mode=0o700, exist_ok=True)
root = parent / ('release-' + packet['run_key'])
if root.is_symlink(): raise RuntimeError('invalid release directory')
"""


def upload_bundle(api, vm, location, run_key, manifest, bundle):
    data = bundle.read_bytes()
    release = manifest["release_id"]
    commit = manifest["git"]["commit"]
    parts = 0
    for offset in range(0, len(data), CHUNK_BYTES):
        parts += 1
        chunk = data[offset : offset + CHUNK_BYTES]
        packet = {
            "run_key": run_key,
            "part": parts,
            "chunk": base64.b64encode(chunk).decode(),
            "sha256": hashlib.sha256(chunk).hexdigest(),
            "commit": commit,
            "release_id": release,
        }
        script = python_script(
            STAGING
            + """
import base64, hashlib, json
root.mkdir(mode=0o700, exist_ok=True)
data = base64.b64decode(packet['chunk'], validate=True)
if hashlib.sha256(data).hexdigest() != packet['sha256']:
    raise RuntimeError('chunk integrity failure')
with (root / ('part-%03d' % packet['part'])).open('xb') as output:
    output.write(data)
proof = {key:packet[key] for key in ('commit','release_id','part','sha256')}
print('BOOKFINDER_RELEASE_RESULT=' + json.dumps(proof | {'status':'ok','operation':'upload'}))
""",
            packet,
        )
        receipt = publish(
            api,
            vm,
            location,
            f"bookfinder-{run_key}-part-{parts}",
            script,
            "upload",
            commit,
            release,
            timeout=300,
            cleanup=False,
        )
        if (receipt.get("part"), receipt.get("sha256")) != (parts, packet["sha256"]):
            raise RuntimeError("Azure 返回的分段编号或 SHA-256 不符")
    return parts


def remote_script(manifest, controller, bundle_sha, controller_sha, operation, run_key, parts):
    packet = {
        "release_id": manifest["release_id"],
        "commit": manifest["git"]["commit"],
        "operation": operation,
        "bundle_sha": bundle_sha,
        "controller_sha": controller_sha,
        "controller": base64.b64encode(controller.read_bytes()).decode(),
        "run_key": run_key,
        "parts": parts,
    }
    program = (
        STAGING
        + """
import base64, hashlib, importlib.util, json, shutil, subprocess, sys
if not root.is_dir(): raise RuntimeError('staged parts missing')
try:
    bundle = root / 'release.tar.gz'
    controller = root / 'deploy.py'
    with bundle.open('xb') as output:
        for index in range(1, packet['parts'] + 1):
            with (root / ('part-%03d' % index)).open('rb') as part:
                shutil.copyfileobj(part, output)
    data = base64.b64decode(packet['controller'], validate=True)
    if hashlib.sha256(data).hexdigest() != packet['controller_sha']:
        raise RuntimeError('controller integrity failure')
    with controller.open('xb') as output:
        output.write(data)
    spec = importlib.util.spec_from_file_location('release_control', controller)
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    metadata, _ = module.read_bundle(bundle, packet['bundle_sha'])
    if metadata['git']['commit'] != packet['commit']:
        raise RuntimeError('commit mismatch')
    operation = packet['operation']
    if operation == 'verify':
        command = [sys.executable, str(controller), 'status']
    else:
        target = Path('/usr/local/lib/bookfinder-deploy/deploy.py')
        module.atomic_write(target, controller.read_bytes(), 0o700)
        command = [sys.executable, str(target)]
        command += (['install', str(bundle), '--sha256', packet['bundle_sha']]
                    if operation == 'deploy' else [operation])
    result = subprocess.run(command, capture_output=True, text=True, timeout=3500)
    if result.returncode:
        print('BOOKFINDER_CONTROLLER_FAILED', flush=True)
        raise SystemExit(result.returncode)
    state = json.loads(result.stdout)
    if operation == 'verify':
        active = subprocess.run(['systemctl','is-active','bookfinder-worker'],
                                capture_output=True, text=True)
        if active.returncode: raise RuntimeError('existing worker is not active')
    proof = {'status':'ok', 'operation':operation, 'commit':packet['commit'],
             'release_id':packet['release_id'], 'deployment':state,
             'production_changed':operation != 'verify'}
finally:
    shutil.rmtree(root)
print('BOOKFINDER_RELEASE_RESULT=' + json.dumps(proof), flush=True)
"""
    )
    return python_script(program, packet)


def execution_result(resource, operation, commit, release):
    view = resource.get("properties", {}).get("instanceView", {}) or {}
    state = view.get("executionState")
    if state in {"Failed", "TimedOut", "Canceled"}:
        raise RuntimeError("远端命令失败：" + state)
    if state != "Succeeded":
        return None
    if view.get("exitCode") != 0:
        raise RuntimeError("远端脚本退出码非零，发布未成功")
    records = [
        line[len(MARKER) :]
        for line in view.get("output", "").splitlines()
        if line.startswith(MARKER)
    ]
    if len(records) != 1:
        raise RuntimeError("远端缺少唯一的发布结果，不能按控制面成功判定发布成功")
    proof = json.loads(records[0])
    if (
        proof.get("status") != "ok"
        or proof.get("operation") != operation
        or proof.get("commit") != commit
        or proof.get("release_id") != release
    ):
        raise RuntimeError("远端发布结果与本次请求不符")
    return proof


def delete_commands(api, vm_path, names):
    for name in names:
        try:
            api.request("DELETE", f"{vm_path}/runCommands/{name}?api-version={API_VERSION}")
        except AzureError:
            print(json.dumps({"warning": "COMMAND_CLEANUP_PENDING", "command": name}))


def publish(
    api,
    vm_path,
    location,
    name,
    script,
    operation,
    commit,
    release,
    timeout=3900,
    pause=time.sleep,
    *,
    cleanup=True,
):
    path = vm_path + "/runCommands/" + name
    uri = path + "?api-version=" + API_VERSION
    if api.optional(uri) is not None:
        raise RuntimeError("命令名称已存在；请检查既有执行结果，不重复提交")
    body = {
        "location": location,
        "properties": {
            "source": {"script": script},
            "asyncExecution": True,
            "timeoutInSeconds": 3600,
            "treatFailureAsDeploymentFailure": True,
        },
    }
    if len(json.dumps(body).encode()) >= MAX_REQUEST_BYTES:
        raise ValueError("Azure 管理请求超过大小限制")
    try:
        api.request("PUT", uri, body)
    except AzureError as exc:
        if exc.status != 0:
            raise
        # 网络中断时命令可能已开始，只查询同一资源，不重新 PUT。
    deadline = time.monotonic() + timeout
    previous = None
    while time.monotonic() < deadline:
        resource = api.optional(uri + "&$expand=instanceView")
        if resource is not None:
            state = (resource.get("properties", {}).get("instanceView") or {}).get("executionState")
            if state != previous:
                print(json.dumps({"command": name, "state": state}), flush=True)
                previous = state
            proof = execution_result(resource, operation, commit, release)
            if proof is not None:
                if cleanup:
                    delete_commands(api, vm_path, (name,))
                return proof
        pause(5)
    raise RuntimeError("等待远端执行超时；未删除可能仍在执行的命令，请先核查再重试")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifact-dir", type=Path, required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--controller-sha256", required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument(
        "--operation", choices=("verify", "deploy", "rollback", "recover"), required=True
    )
    parser.add_argument("--run-key", default="local-" + uuid4().hex[:16])
    args = parser.parse_args()
    for variable in (
        "AZURE_SUBSCRIPTION_ID",
        "AZURE_RESOURCE_GROUP",
        "AZURE_VM_NAME",
        "AZURE_LOCATION",
    ):
        if not os.environ.get(variable):
            parser.error("缺少配置：" + variable)
    if not re.fullmatch(r"[A-Za-z0-9-]{1,45}", args.run_key):
        parser.error("run-key 格式错误")
    manifest, bundle, controller = validate_artifact(
        args.artifact_dir, args.sha256, args.controller_sha256, args.commit
    )
    subscription = os.environ["AZURE_SUBSCRIPTION_ID"]
    vm = (
        f"/subscriptions/{subscription}/resourceGroups/{os.environ['AZURE_RESOURCE_GROUP']}"
        f"/providers/Microsoft.Compute/virtualMachines/{os.environ['AZURE_VM_NAME']}"
    )
    api = AzureAPI(subscription)
    location = os.environ["AZURE_LOCATION"]
    parts = upload_bundle(api, vm, location, args.run_key, manifest, bundle)
    script = remote_script(
        manifest,
        controller,
        args.sha256,
        args.controller_sha256,
        args.operation,
        args.run_key,
        parts,
    )
    result = publish(
        api,
        vm,
        location,
        "bookfinder-" + args.run_key,
        script,
        args.operation,
        args.commit,
        manifest["release_id"],
        cleanup=False,
    )
    print(json.dumps(result))
    # 发布完成后统一清理，避免删除上一段命令与创建下一段争用 VM 管理操作。
    names = [f"bookfinder-{args.run_key}-part-{index}" for index in range(1, parts + 1)]
    delete_commands(api, vm, ["bookfinder-" + args.run_key, *names])
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with Path(summary).open("a", encoding="utf-8") as output:
            output.write(
                f"操作：`{args.operation}`\n\n提交：`{args.commit}`\n\n"
                f"发布包：`{manifest['release_id']}`\n\n结果：通过。\n"
            )


if __name__ == "__main__":
    try:
        main()
    except (AzureError, RuntimeError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1) from None
