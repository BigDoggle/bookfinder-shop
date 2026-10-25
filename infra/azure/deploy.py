"""单机版本发布、失败回退与中断恢复。只安装代码，不迁移数据库或删除业务文件。"""

import argparse
import hashlib
import io
import json
import os
import re
import stat
import subprocess
import sys
import tarfile
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4


class DeploymentError(Exception):
    pass


def release_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,79}", value):
        raise DeploymentError("版本号格式错误")
    return value


def atomic_write(path, content, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + uuid4().hex)
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(fd, "wb") as output:
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
        if os.name != "nt":
            descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
    finally:
        temporary.unlink(missing_ok=True)


def write_json(path, value):
    atomic_write(path, json.dumps(value, ensure_ascii=False, indent=2).encode())


@contextmanager
def deployment_lock(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as lock:
        lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                lock.write(b"0")
                lock.flush()
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise DeploymentError("已有发布或回退正在执行") from None
        try:
            yield
        finally:
            lock.seek(0)
            if os.name == "nt":
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def read_bundle(path, expected_sha256, allow_dirty=False):
    if not re.fullmatch(r"[a-f0-9]{64}", expected_sha256):
        raise DeploymentError("必须提供发布包的 SHA-256")
    if path.stat().st_size > 50 * 1024**2:
        raise DeploymentError("发布包超过 50MiB 上限")
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != expected_sha256:
        raise DeploymentError("发布包 SHA-256 不符")
    files = {}
    # 不使用 extractall：拒绝路径穿越、链接、重复成员和未声明的文件。
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        for member in archive:
            if (
                not member.isfile()
                or member.name != Path(member.name).name
                or "\\" in member.name
                or member.name in files
                or member.size > 25 * 1024**2
                or len(files) >= 8
            ):
                raise DeploymentError("发布包包含不允许的成员")
            files[member.name] = archive.extractfile(member).read()
    manifest = json.loads(files["release.json"])
    release_id(manifest["release_id"])
    if (
        manifest.get("schema_version") != 1
        or manifest.get("python") != "3.12"
        or manifest.get("platform") != "linux-x86_64"
    ):
        raise DeploymentError("不支持此发布包格式或目标平台")
    if manifest["git"]["dirty"] and not allow_dirty:
        raise DeploymentError("正式发布拒绝未提交的工作区；请先提交所需代码")
    wheel = manifest["wheel"]
    if not re.fullmatch(r"bookfinder_shop-[A-Za-z0-9_.+\-]+\.whl", wheel):
        raise DeploymentError("应用 wheel 文件名错误")
    expected = {wheel, "requirements.lock", "worker.service"}
    if set(manifest["files"]) != expected or set(files) != expected | {"release.json"}:
        raise DeploymentError("发布包文件清单错误")
    for name, digest in manifest["files"].items():
        if hashlib.sha256(files[name]).hexdigest() != digest:
            raise DeploymentError("发布包内部文件校验失败")
    return manifest, files


class Systemd:
    def __init__(self, root, data, config, unit):
        self.root, self.data, self.config, self.unit = root, data, config, unit
        self.name = unit.stem
        if unit.suffix != ".service" or not re.fullmatch(r"[A-Za-z0-9_-]+", self.name):
            raise DeploymentError("systemd 服务文件名格式错误")

    @staticmethod
    def command(arguments, timeout=1100):
        result = subprocess.run(arguments, capture_output=True, timeout=timeout)
        if result.returncode:
            # 命令输出可能包含连接参数或包索引；不回显原始输出。
            raise DeploymentError(
                f"操作失败：{Path(arguments[0]).name}，退出码 {result.returncode}"
            )
        return result.stdout.decode("utf-8", errors="replace")

    def stop(self):
        if self.unit.exists():
            self.command(["systemctl", "stop", self.name])
            value = self.command(["systemctl", "show", self.name, "-p", "MainPID", "--value"])
            if value.strip() != "0":
                raise DeploymentError("旧 worker 尚未退出，停止切换")

    def start(self):
        self.command(["systemctl", "daemon-reload"])
        self.command(["systemctl", "reset-failed", self.name])
        self.command(["systemctl", "enable", "--now", self.name])

    def probe(self, directory, pid=None):
        arguments = [
            "systemd-run",
            "--quiet",
            "--wait",
            "--pipe",
            "--collect",
            "--unit=bookfinder-check-" + uuid4().hex,
            "-p",
            "User=bookfinder",
            "-p",
            "Group=bookfinder",
            "-p",
            "EnvironmentFile=" + str(self.config),
            "-p",
            "ProtectHome=true",
            "-p",
            "ProtectSystem=strict",
            "-p",
            "ReadWritePaths=" + str(self.data),
            "--",
            str(directory / "venv/bin/python"),
            "-m",
            "bookfinder_shop.runtime",
            "--storage-root",
            str(self.data / "files"),
            "--release-file",
            str(directory / "release.json"),
        ]
        if pid is not None:
            arguments += ["--worker-pid", str(pid)]
        self.command(arguments, timeout=40)

    def healthy(self, directory, *, legacy=False, timeout=75, stable_seconds=15):
        deadline, stable, last = time.monotonic() + timeout, None, None
        while time.monotonic() < deadline:
            try:
                fields = self.command(
                    [
                        "systemctl",
                        "show",
                        self.name,
                        "-p",
                        "ActiveState",
                        "-p",
                        "SubState",
                        "-p",
                        "MainPID",
                        "-p",
                        "NRestarts",
                    ],
                    timeout=10,
                )
                fields = dict(line.split("=", 1) for line in fields.splitlines() if "=" in line)
                pid = int(fields["MainPID"])
                if fields["ActiveState"] != "active" or fields["SubState"] != "running" or not pid:
                    raise DeploymentError("worker 未运行")
                self.probe(directory, None if legacy else pid)
                identity = (pid, fields["NRestarts"])
                if identity != last:
                    last, stable = identity, time.monotonic()
                if time.monotonic() - stable >= stable_seconds:
                    return
            except (DeploymentError, ValueError, KeyError):
                stable, last = None, None
            time.sleep(2)
        raise DeploymentError("worker 连续运行检查未通过")


class Deployer:
    def __init__(self, root, data, config, unit, service=None):
        self.root, self.data, self.config, self.unit = root, data, config, unit
        self.releases = root / "releases"
        self.state_file = root / "deployment.json"
        self.journal = root / "transaction.json"
        self.service = service or Systemd(root, data, config, unit)

    def directory(self, identifier):
        path = self.releases / release_id(identifier)
        if (
            self.releases.is_symlink()
            or path.is_symlink()
            or path.resolve().parent != self.releases.resolve()
        ):
            raise DeploymentError("版本目录不能越界或为符号链接")
        return path

    def get_state(self, probe_id=None):
        if self.state_file.exists():
            return json.loads(self.state_file.read_text("utf-8"))
        if (self.root / "current").exists() or (self.root / "current").is_symlink():
            raise DeploymentError("存在 current 但缺少发布记录，不能接管未知版本")
        active = None
        if self.unit.exists():
            active = {"kind": "legacy"}
            if probe_id is not None:
                backup = self.root / "legacy-worker.service"
                if not backup.exists():
                    atomic_write(backup, self.unit.read_bytes())
                active["probe"] = probe_id
        return {"active": active, "previous": None}

    def link(self, identifier):
        target = self.directory(identifier)
        current = self.root / "current"
        if current.exists() and not current.is_symlink():
            raise DeploymentError("current 必须是符号链接")
        temp = self.root / (".current-" + uuid4().hex)
        try:
            temp.symlink_to(target, target_is_directory=True)
            os.replace(temp, current)
        finally:
            temp.unlink(missing_ok=True)

    def activate(self, reference):
        self.service.stop()
        if reference and reference["kind"] == "release":
            directory = self.directory(reference["id"])
            template = (directory / "worker.service").read_text("utf-8")
            for key, value in {"ROOT": self.root, "DATA": self.data, "CONFIG": self.config}.items():
                template = template.replace("@" + key + "@", str(value))
            self.link(reference["id"])
            atomic_write(self.unit, template.encode(), 0o644)
            self.service.start()
            self.service.healthy(directory)
        else:
            (self.root / "current").unlink(missing_ok=True)
            if reference and reference["kind"] == "legacy":
                atomic_write(self.unit, (self.root / "legacy-worker.service").read_bytes(), 0o644)
                self.service.start()
                self.service.healthy(self.directory(reference["probe"]), legacy=True)
            elif reference is None:
                self.unit.unlink(missing_ok=True)
            else:
                raise DeploymentError("无效的历史版本记录")

    def change(self, target, before):
        write_json(self.journal, {"before": before, "target": target})
        try:
            self.activate(target)
            state = {"active": target, "previous": before["active"]}
            write_json(self.state_file, state)
        except BaseException:
            # 恢复失败时保留事务记录，下一次只能执行 recover，避免掩盖半完成状态。
            try:
                self.activate(before["active"])
            except BaseException:
                raise DeploymentError("发布失败，恢复也失败；事务已保留，请执行 recover") from None
            write_json(self.state_file, before)
            self.journal.unlink()
            raise
        self.journal.unlink()
        return state

    def install(self, bundle, sha256, allow_dirty=False, installer=None):
        if self.journal.exists():
            raise DeploymentError("存在未完成发布，请先执行 recover")
        manifest, files = read_bundle(bundle, sha256, allow_dirty)
        directory = self.directory(manifest["release_id"])
        if directory.exists():
            raise DeploymentError("版本已经存在；版本目录不可覆盖，请使用新版本号")
        self.releases.mkdir(parents=True, exist_ok=True)
        directory.mkdir(mode=0o755)
        for name, value in files.items():
            atomic_write(directory / name, value, 0o644)
        if installer:
            installer(directory, manifest)
        else:
            self.service.command([sys.executable, "-m", "venv", str(directory / "venv")])
            python = str(directory / "venv/bin/python")
            self.service.command(
                [
                    python,
                    "-m",
                    "pip",
                    "--isolated",
                    "install",
                    "--disable-pip-version-check",
                    "--index-url",
                    "https://pypi.org/simple",
                    "--require-hashes",
                    "--only-binary=:all:",
                    "-r",
                    str(directory / "requirements.lock"),
                ]
            )
            self.service.command(
                [
                    python,
                    "-m",
                    "pip",
                    "--isolated",
                    "install",
                    "--no-deps",
                    "--no-index",
                    str(directory / manifest["wheel"]),
                ]
            )
            self.service.command([python, "-m", "pip", "check"])
        self.service.probe(directory)
        before = self.get_state(manifest["release_id"])
        return self.change({"kind": "release", "id": manifest["release_id"]}, before)

    def rollback(self):
        if self.journal.exists():
            raise DeploymentError("存在未完成发布，请先执行 recover")
        before = self.get_state()
        if not before["previous"]:
            raise DeploymentError("没有可回退的上一版本")
        return self.change(before["previous"], before)

    def recover(self):
        if not self.journal.exists():
            raise DeploymentError("没有待恢复的发布事务")
        before = json.loads(self.journal.read_text("utf-8"))["before"]
        self.activate(before["active"])
        write_json(self.state_file, before)
        self.journal.unlink()
        return before


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("/opt/bookfinder"))
    parser.add_argument("--data", type=Path, default=Path("/var/lib/bookfinder"))
    parser.add_argument("--config", type=Path, default=Path("/etc/bookfinder/worker.env"))
    parser.add_argument(
        "--unit", type=Path, default=Path("/etc/systemd/system/bookfinder-worker.service")
    )
    commands = parser.add_subparsers(dest="action", required=True)
    install = commands.add_parser("install")
    install.add_argument("bundle", type=Path)
    install.add_argument("--sha256", required=True)
    install.add_argument("--allow-dirty", action="store_true", help="仅用于未提交工作区的显式验证")
    commands.add_parser("rollback")
    commands.add_parser("recover")
    commands.add_parser("status")
    args = parser.parse_args()
    try:
        if sys.platform != "linux" or os.geteuid() != 0 or sys.version_info[:2] != (3, 12):
            raise DeploymentError("发布控制器需要 Linux 上的 root 和 Python 3.12")
        for path in (args.root, args.data, args.config, args.unit):
            if not path.is_absolute() or re.search(r'[\s"\\%@]', str(path)):
                raise DeploymentError("部署路径必须是无特殊字符的绝对路径")
        config = args.config.stat()
        if config.st_uid != 0 or stat.S_IMODE(config.st_mode) != 0o600:
            raise DeploymentError("配置文件必须属于 root，权限为 600")
        old_umask = os.umask(0o022)
        try:
            deployer = Deployer(args.root, args.data, args.config, args.unit)
            with deployment_lock(args.root / ".deploy.lock"):
                if args.action == "install":
                    import pwd

                    account = pwd.getpwnam("bookfinder")
                    args.data.mkdir(parents=True, exist_ok=True)
                    for name in ("files", "runtime", "logs"):
                        folder = args.data / name
                        if folder.is_symlink():
                            raise DeploymentError("业务目录不能是符号链接")
                        if not folder.exists():
                            folder.mkdir(mode=0o750)
                            os.chown(folder, account.pw_uid, account.pw_gid)
                    result = deployer.install(args.bundle, args.sha256, args.allow_dirty)
                else:
                    result = getattr(
                        deployer, "get_state" if args.action == "status" else args.action
                    )()
                print(json.dumps(result, ensure_ascii=False))
        finally:
            os.umask(old_umask)
        return 0
    except Exception as exc:
        message = str(exc) if isinstance(exc, DeploymentError) else type(exc).__name__
        print(
            json.dumps({"status": "failed", "error": message}, ensure_ascii=False), file=sys.stderr
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
