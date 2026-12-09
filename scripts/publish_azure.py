"""以 OIDC 启动 Azure 发布命令，由 VM 下载并查验 GitHub Actions 产物。"""

import argparse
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
from azure_release_vm import TOKEN_VARIABLE, valid_repository

MARKER = "BOOKFINDER_RELEASE_RESULT="
API_VERSION = "2024-07-01"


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
    return manifest, bundles[0]


def remote_script(packet):
    source = Path(__file__).with_name("azure_release_vm.py").read_text("utf-8")
    return (
        "#!/bin/sh\nset -eu\numask 077\npython3 - <<'BOOKFINDER_PY'\n"
        + source
        + f"\ntry:\n    run_release({packet!r})\n"
        + "except Exception as exc:\n"
        + '    print("BOOKFINDER_RELEASE_ERROR=" + type(exc).__name__, flush=True)\n'
        + "    raise SystemExit(1) from None\nBOOKFINDER_PY\n"
    )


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
    artifact_token=None,
):
    uri = f"{vm_path}/runCommands/{name}?api-version={API_VERSION}"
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
    if artifact_token is not None:
        body["properties"]["protectedParameters"] = [
            {"name": TOKEN_VARIABLE, "value": artifact_token},
        ]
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
                try:
                    api.request("DELETE", uri)
                except AzureError:
                    print(json.dumps({"warning": "COMMAND_CLEANUP_PENDING", "command": name}))
                return proof
        pause(5)
    raise RuntimeError("等待远端执行超时；未删除可能仍在执行的命令，请先核查再重试")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifact-dir", type=Path, required=True)
    parser.add_argument("--artifact-id", type=int, required=True)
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
    artifact_token = os.environ.pop(TOKEN_VARIABLE, "")
    repository = os.environ.get("GITHUB_REPOSITORY", "")
    if not (artifact_token and valid_repository(repository) and args.artifact_id > 0):
        parser.error("缺少 GitHub Actions 产物或只读凭据")
    if not re.fullmatch(r"[A-Za-z0-9-]{1,45}", args.run_key):
        parser.error("run-key 格式错误")
    manifest, bundle = validate_artifact(
        args.artifact_dir, args.sha256, args.controller_sha256, args.commit
    )
    subscription = os.environ["AZURE_SUBSCRIPTION_ID"]
    vm = (
        f"/subscriptions/{subscription}/resourceGroups/{os.environ['AZURE_RESOURCE_GROUP']}"
        f"/providers/Microsoft.Compute/virtualMachines/{os.environ['AZURE_VM_NAME']}"
    )
    script = remote_script(
        {
            "repository": repository,
            "artifact_id": args.artifact_id,
            "bundle_name": bundle.name,
            "release_id": manifest["release_id"],
            "commit": args.commit,
            "operation": args.operation,
            "bundle_sha": args.sha256,
            "controller_sha": args.controller_sha256,
        }
    )
    result = publish(
        AzureAPI(subscription),
        vm,
        os.environ["AZURE_LOCATION"],
        "bookfinder-" + args.run_key,
        script,
        args.operation,
        args.commit,
        manifest["release_id"],
        artifact_token=artifact_token,
    )
    print(json.dumps(result))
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
