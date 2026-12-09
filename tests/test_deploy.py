"""发布故障场景：校验、回退、并发互斥和发布中断；不连接生产服务。"""

import hashlib
import io
import json
import os
import sqlite3
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from bookfinder_shop.runtime import check_runtime

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "infra/azure"))
from deploy import (  # noqa: E402
    Deployer,
    DeploymentError,
    deployment_lock,
    read_bundle,
    write_json,
)


class RuntimeTests(unittest.TestCase):
    def test_web_release_checks_sqlite_without_a_postgres_connection(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            database = directory / "web.sqlite3"
            release_file = directory / "release.json"
            release_file.write_text('{"release_id":"new","components":["agent"]}', "utf-8")
            env = {"API_KEY_DEEPSEEK": "test", "BOOKFINDER_SQLITE_PATH": str(database)}
            with (
                patch.dict(os.environ, env, clear=True),
                patch("bookfinder_shop.runtime.psycopg.connect") as postgres,
                patch("bookfinder_shop.runtime.check_agent_http") as http,
            ):
                check_runtime(directory / "files", release_file)
                self.assertFalse(database.exists())
                with self.assertRaises(sqlite3.OperationalError):
                    check_runtime(directory / "files", release_file, worker_pid=12)
                for path, table in (
                    (database, "conversations"),
                    (database.with_suffix(".sqlite3.checkpoints"), "checkpoints"),
                ):
                    conn = sqlite3.connect(path)
                    try:
                        conn.execute(f"CREATE TABLE {table} (id TEXT)")
                    finally:
                        conn.close()
                check_runtime(directory / "files", release_file, worker_pid=12)
                postgres.assert_not_called()
                http.assert_called_once_with(12, "new")


def bundle(directory, identifier, extra=None):
    wheel = "bookfinder_shop-0.1.0-py3-none-any.whl"
    files = {
        wheel: b"fixture",
        "requirements.lock": b"fixture",
        "worker.service": b"ExecStart=@ROOT@/current/venv/bin/bookfinder\n",
    }
    manifest = {
        "schema_version": 1,
        "release_id": identifier,
        "python": "3.12",
        "platform": "linux-x86_64",
        "git": {"dirty": False},
        "wheel": wheel,
        "files": {k: hashlib.sha256(v).hexdigest() for k, v in files.items()},
    }
    files["release.json"] = json.dumps(manifest).encode()
    if extra:
        files.update(extra)
    path = directory / (identifier + ".tgz")
    with tarfile.open(path, "w:gz") as archive:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return path, hashlib.sha256(path.read_bytes()).hexdigest()


class FakeService:
    def __init__(self):
        self.fail = set()
        self.preflight_failure = False
        self.events = []

    def probe(self, directory, pid=None):
        if self.preflight_failure:
            raise DeploymentError("preflight failed")

    def stop(self):
        self.events.append("stop")

    def start(self):
        self.events.append("start")

    def healthy(self, directory, legacy=False):
        self.events.append(("health", directory.name, legacy))
        if directory.name in self.fail and not legacy:
            raise DeploymentError("unhealthy")


@unittest.skipUnless(sys.platform == "linux", "发布控制器在 Linux 验证真实符号链接与文件锁")
class DeploymentTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        self.root = self.base / "app"
        self.root.mkdir()
        self.data = self.base / "data"
        self.data.mkdir()
        (self.data / "accepted.pdf").write_bytes(b"do not replace")
        self.config = self.base / "worker.env"
        self.config.write_text("secret-placeholder", encoding="utf-8")
        self.unit = self.base / "worker.service"
        self.service = FakeService()
        self.deployer = Deployer(self.root, self.data, self.config, self.unit, self.service)

    def install(self, identifier):
        path, sha = bundle(self.base, identifier)
        return self.deployer.install(path, sha, installer=lambda *_: None)

    def assert_data_preserved(self):
        self.assertEqual((self.data / "accepted.pdf").read_bytes(), b"do not replace")
        self.assertEqual(self.config.read_text(), "secret-placeholder")

    def test_install_and_manual_rollback_preserve_data(self):
        self.install("a")
        self.install("b")
        self.deployer.rollback()
        self.assertEqual((self.root / "current").resolve(), self.root / "releases/a")
        self.assertEqual(self.deployer.get_state()["previous"]["id"], "b")
        self.assert_data_preserved()

    def test_unhealthy_version_restores_old_version_and_unit(self):
        self.install("a")
        previous = self.unit.read_bytes()
        self.service.fail.add("b")
        with self.assertRaises(DeploymentError):
            self.install("b")
        self.assertEqual(self.unit.read_bytes(), previous)
        self.assertEqual(self.deployer.get_state()["active"]["id"], "a")
        self.assertFalse(self.deployer.journal.exists())
        self.assert_data_preserved()

    def test_first_upgrade_restores_legacy_service_on_failure(self):
        self.unit.write_bytes(b"original service")
        self.service.fail.add("a")
        with self.assertRaises(DeploymentError):
            self.install("a")
        self.assertEqual(self.unit.read_bytes(), b"original service")
        self.assertFalse((self.root / "current").exists())
        self.assertEqual(self.deployer.get_state()["active"]["kind"], "legacy")

    def test_preflight_failure_never_stops_old_service(self):
        self.unit.write_bytes(b"original service")
        self.service.preflight_failure = True
        with self.assertRaises(DeploymentError):
            self.install("a")
        self.assertEqual(self.service.events, [])
        self.assertEqual(self.unit.read_bytes(), b"original service")

    def test_interrupted_switch_requires_recovery(self):
        self.install("a")
        before = self.deployer.get_state()
        self.deployer.directory("b").mkdir()
        write_json(
            self.deployer.journal, {"before": before, "target": {"kind": "release", "id": "b"}}
        )
        self.deployer.link("b")
        with self.assertRaises(DeploymentError):
            self.install("c")
        self.deployer.recover()
        self.assertEqual((self.root / "current").resolve(), self.root / "releases/a")

    def test_failed_recovery_keeps_transaction_for_retry(self):
        self.install("a")
        self.service.fail.update({"a", "b"})
        with self.assertRaises(DeploymentError):
            self.install("b")
        self.assertTrue(self.deployer.journal.exists())
        self.service.fail.clear()
        self.deployer.recover()
        self.assertFalse(self.deployer.journal.exists())
        self.assertEqual(self.deployer.get_state()["active"]["id"], "a")

    def test_hash_and_archive_members_checked_before_install(self):
        path, sha = bundle(self.base, "a", {"../escape": b"invalid"})
        with self.assertRaises(DeploymentError):
            read_bundle(path, sha)
        with self.assertRaises(DeploymentError):
            read_bundle(path, "0" * 64)
        self.assertFalse((self.base / "escape").exists())
        self.assertEqual(self.service.events, [])

    def test_same_release_is_immutable_and_deployments_are_exclusive(self):
        self.install("a")
        self.service.events.clear()
        with self.assertRaises(DeploymentError):
            self.install("a")
        self.assertEqual(self.service.events, [])
        with deployment_lock(self.root / ".deploy.lock"):
            with self.assertRaises(DeploymentError):
                with deployment_lock(self.root / ".deploy.lock"):
                    self.fail("must not acquire concurrent lock")
