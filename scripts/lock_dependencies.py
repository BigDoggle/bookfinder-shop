"""显式更新发布依赖锁；日常构建不会重新解析版本。"""

import hashlib
import json
import subprocess
import sys
import tomllib
from pathlib import Path


def dependency_digest(root):
    project = tomllib.loads((root / "pyproject.toml").read_text("utf-8"))["project"]
    spec = {k: project[k] for k in ("requires-python", "dependencies")}
    return hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()


def build_digest(root):
    # 指纹描述文本内容，避免 Windows 的 CRLF 使 Linux 拒绝同一份锁文件。
    content = (root / "requirements/build.in").read_text("utf-8")
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def main():
    root = Path(__file__).resolve().parents[1]
    for name, source, options, digest in (
        (
            "runtime",
            "pyproject.toml",
            ["--python-platform", "x86_64-unknown-linux-gnu"],
            dependency_digest(root),
        ),
        (
            "build",
            "requirements/build.in",
            ["--universal"],
            build_digest(root),
        ),
    ):
        target = root / f"requirements/{name}.lock"
        subprocess.run(
            [
                sys.executable,
                "-m",
                "uv",
                "pip",
                "compile",
                source,
                "--python-version",
                "3.12",
                *options,
                "--generate-hashes",
                "--index-url",
                "https://pypi.org/simple",
                "--no-header",
                "-q",
                "-o",
                str(target),
            ],
            cwd=root,
            check=True,
        )
        content = target.read_text("utf-8")
        target.write_text(f"# dependency-spec-sha256: {digest}\n" + content, encoding="utf-8")
    print("已更新构建与 Linux/Python 3.12 运行依赖锁")


if __name__ == "__main__":
    main()
