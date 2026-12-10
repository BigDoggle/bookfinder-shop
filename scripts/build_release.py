"""从明确的源码快照构建发布包；不读取或打包本机配置和业务文件。"""

import argparse
import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import venv
from pathlib import Path

from lock_dependencies import build_digest, dependency_digest


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args]).decode().strip()


def build(root, identifier, output, allow_dirty=False):
    # 复用控制器对版本号的约束，避免构建和安装各自解释版本名。
    sys.path.insert(0, str(root / "infra/azure"))
    from deploy import release_id

    release_id(identifier)
    dirty = bool(git(root, "status", "--porcelain"))
    if dirty and not allow_dirty:
        raise ValueError("工作区有未提交内容；请先提交，验证包可显式使用 --allow-dirty")
    for name, digest in (
        ("runtime", dependency_digest(root)),
        ("build", build_digest(root)),
    ):
        header = (root / f"requirements/{name}.lock").read_text("utf-8").splitlines()[0]
        if header != "# dependency-spec-sha256: " + digest:
            raise ValueError("依赖声明已变化，请先执行 scripts/lock_dependencies.py")
    output.mkdir(parents=True, exist_ok=True)
    destination = output / f"bookfinder-{identifier}.tar.gz"
    if destination.exists():
        raise FileExistsError("发布包已存在，不覆盖同版本产物")
    with tempfile.TemporaryDirectory(prefix="bookfinder-build-") as temp:
        temporary = Path(temp)
        source = temporary / "source"
        source.mkdir()
        # 明确的白名单；不遍历 Git 历史，不依赖 .gitignore 过滤秘密文件。
        paths = [root / "README.md", root / "pyproject.toml"]
        static = root / "src/bookfinder_shop/agent/static"
        fonts = static / "fonts"
        paths += [
            p
            for p in (root / "src/bookfinder_shop").rglob("*")
            if p.is_file()
            and (
                p.suffix in {".py", ".sql", ".html", ".css", ".js"}
                or (p.parent == fonts and (p.suffix == ".woff2" or p.name == "OFL.txt"))
                or (p.parent == static and p.name == "markdown-it.LICENSE")
            )
            and "__pycache__" not in p.parts
        ]
        digest = hashlib.sha256()
        for path in sorted(paths):
            if path.is_symlink():
                raise ValueError("源码白名单不接受符号链接")
            relative = path.relative_to(root)
            data = path.read_bytes()
            digest.update(str(relative).replace("\\", "/").encode() + b"\0" + data)
            target = source / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        environment = temporary / "builder"
        venv.EnvBuilder(with_pip=True).create(environment)
        python = environment / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        subprocess.run(
            [
                str(python),
                "-m",
                "pip",
                "--isolated",
                "install",
                "-q",
                "--disable-pip-version-check",
                "--index-url",
                "https://pypi.org/simple",
                "--require-hashes",
                "--only-binary=:all:",
                "-r",
                str(root / "requirements/build.lock"),
            ],
            check=True,
        )
        subprocess.run(
            [
                str(python),
                "-m",
                "build",
                "--wheel",
                "--no-isolation",
                "--outdir",
                str(temporary / "dist"),
                str(source),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
        )
        (wheel,) = (temporary / "dist").glob("*.whl")
        files = {
            wheel.name: wheel.read_bytes(),
            "requirements.lock": (root / "requirements/runtime.lock").read_bytes(),
            "worker.service": (root / "infra/azure/bookfinder-worker.service").read_bytes(),
        }
        manifest = {
            "schema_version": 1,
            "release_id": identifier,
            "python": "3.12",
            "platform": "linux-x86_64",
            "components": ["agent"],
            "wheel": wheel.name,
            "git": {"commit": git(root, "rev-parse", "HEAD"), "dirty": dirty},
            "source_sha256": digest.hexdigest(),
            "files": {name: hashlib.sha256(data).hexdigest() for name, data in files.items()},
        }
        files["release.json"] = json.dumps(manifest, ensure_ascii=False, indent=2).encode()
        with tarfile.open(destination, "w:gz") as archive:
            for name, data in sorted(files.items()):
                info = tarfile.TarInfo(name)
                info.size, info.mode, info.mtime = len(data), 0o644, 0
                archive.addfile(info, io.BytesIO(data))
    sha = hashlib.sha256(destination.read_bytes()).hexdigest()
    destination.with_suffix(destination.suffix + ".sha256").write_text(
        sha + "  " + destination.name + "\n", encoding="ascii"
    )
    print(json.dumps({"bundle": str(destination), "sha256": sha, "dirty": dirty}))
    return destination


def main():
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("release_id")
    parser.add_argument("--output", type=Path, default=root / "var/releases")
    parser.add_argument("--allow-dirty", action="store_true")
    args = parser.parse_args()
    build(root, args.release_id, args.output, args.allow_dirty)


if __name__ == "__main__":
    main()
