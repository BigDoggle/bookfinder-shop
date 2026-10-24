"""配置指定仓库的 OIDC 身份与单台虚拟机权限，不创建客户端密码。"""

import argparse
import json
import subprocess
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import NAMESPACE_URL, uuid5

from azure_api import AzureAPI


def github_token():
    result = subprocess.run(
        ["git", "credential", "fill"],
        input=b"protocol=https\nhost=github.com\n\n",
        capture_output=True,
        timeout=40,
    )
    if result.returncode:
        raise RuntimeError("需要先完成 GitHub 的 Git 登录")
    return dict(x.split("=", 1) for x in result.stdout.decode().splitlines() if "=" in x)[
        "password"
    ]


def github_request(token, method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    request = Request(
        "https://api.github.com" + path,
        data=data,
        method=method,
        headers={
            "Authorization": "Bearer " + token,
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
        },
    )
    try:
        with urlopen(request, timeout=40) as response:
            content = response.read()
            return json.loads(content) if content else {}
    except HTTPError as exc:
        raise RuntimeError(f"GitHub 配置请求失败：HTTP {exc.code}") from None


def federated_subject(settings, branch):
    # 新仓库的默认前缀包含不可变 ID；读取真实设置，不能按仓库名猜测。
    if settings.get("use_default") is not True:
        raise ValueError("仓库使用自定义 OIDC 模板，需要先明确其主体规则")
    prefix = settings.get("sub_claim_prefix")
    if not isinstance(prefix, str) or not prefix.startswith("repo:"):
        raise ValueError("GitHub 未返回可验证的 OIDC 主体前缀")
    return prefix + ":ref:refs/heads/" + branch


def configure(args):
    token = github_token()
    settings = github_request(
        token, "GET", f"/repos/{args.repository}/actions/oidc/customization/sub"
    )
    subject = federated_subject(settings, args.branch)
    api = AzureAPI(args.subscription)
    group = f"/subscriptions/{args.subscription}/resourceGroups/{args.group}"
    vm = group + "/providers/Microsoft.Compute/virtualMachines/" + args.vm
    api.request("GET", vm + "?api-version=2024-07-01")
    provider = f"/subscriptions/{args.subscription}/providers/Microsoft.ManagedIdentity"
    status = api.request("GET", provider + "?api-version=2021-04-01")["registrationState"]
    if status != "Registered":
        api.request("POST", provider + "/register?api-version=2021-04-01")
        for _ in range(30):
            if (
                api.request("GET", provider + "?api-version=2021-04-01")["registrationState"]
                == "Registered"
            ):
                break
            time.sleep(5)
        else:
            raise RuntimeError("托管身份服务尚在注册，可稍后重新执行")
    identity = (
        group + "/providers/Microsoft.ManagedIdentity/userAssignedIdentities/" + args.identity
    )
    resource = api.optional(identity + "?api-version=2023-01-31")
    if resource is None:
        resource = api.request(
            "PUT",
            identity + "?api-version=2023-01-31",
            {
                "location": args.location,
                "tags": {"project": "bookfinder", "purpose": "github-release"},
            },
        )
    properties = resource["properties"]
    federated = {
        "properties": {
            "issuer": "https://token.actions.githubusercontent.com",
            "subject": subject,
            "audiences": ["api://AzureADTokenExchange"],
        }
    }
    api.request(
        "PUT",
        identity + "/federatedIdentityCredentials/github-release?api-version=2023-01-31",
        federated,
    )
    role_id = str(uuid5(NAMESPACE_URL, vm + "/bookfinder-github-release"))
    definition = (
        f"/subscriptions/{args.subscription}"
        f"/providers/Microsoft.Authorization/roleDefinitions/{role_id}"
    )
    # 权限定义可分配范围是资源组，但真正的角色分配仅绑定这一台 VM。
    role = {
        "properties": {
            "roleName": "Bookfinder GitHub Release " + args.vm,
            "description": "Read one VM and manage its Managed Run Commands only",
            "type": "CustomRole",
            "assignableScopes": [group],
            "permissions": [
                {
                    "actions": [
                        "Microsoft.Compute/virtualMachines/read",
                        "Microsoft.Compute/virtualMachines/runCommands/read",
                        "Microsoft.Compute/virtualMachines/runCommands/write",
                        "Microsoft.Compute/virtualMachines/runCommands/delete",
                    ],
                    "notActions": [],
                    "dataActions": [],
                    "notDataActions": [],
                }
            ],
        }
    }
    api.request("PUT", definition + "?api-version=2022-04-01", role)
    assignment = str(uuid5(NAMESPACE_URL, vm + properties["principalId"] + role_id))
    path = (
        vm
        + "/providers/Microsoft.Authorization/roleAssignments/"
        + assignment
        + "?api-version=2022-04-01"
    )
    if api.optional(path) is None:
        api.request(
            "PUT",
            path,
            {
                "properties": {
                    "roleDefinitionId": definition,
                    "principalId": properties["principalId"],
                    "principalType": "ServicePrincipal",
                }
            },
        )
    variables = {
        "AZURE_CLIENT_ID": properties["clientId"],
        "AZURE_TENANT_ID": properties["tenantId"],
        "AZURE_SUBSCRIPTION_ID": args.subscription,
        "AZURE_RESOURCE_GROUP": args.group,
        "AZURE_VM_NAME": args.vm,
        "AZURE_LOCATION": args.location,
    }
    existing = github_request(token, "GET", f"/repos/{args.repository}/actions/variables")
    names = {item["name"] for item in existing["variables"]}
    for name, value in variables.items():
        base = f"/repos/{args.repository}/actions/variables"
        github_request(
            token,
            "PATCH" if name in names else "POST",
            base + ("/" + name if name in names else ""),
            {"name": name, "value": value},
        )
    return {
        "repository": args.repository,
        "subject": subject,
        "identity": args.identity,
        "vm_scope": vm,
        "client_id": properties["clientId"],
        "variables": list(variables),
        "client_secrets_created": False,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("subscription", "repository", "group", "vm", "location"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--branch", default="main")
    parser.add_argument("--identity", default="id-bookfinder-github")
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    result = configure(args)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
