import hashlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

from bookfinder_shop.books.storage import FileStore


class StorageTests(unittest.TestCase):
    def test_progress_is_read_only_even_when_tail_is_not_checkpointed(self):
        with tempfile.TemporaryDirectory() as directory:
            store = FileStore(Path(directory))
            job_id = uuid4()
            workspace = store.workspace(job_id, "test:1:pdf")
            manifest = workspace.load()
            workspace.partial.write_bytes(b"confirmed-tail")
            workspace.save(
                manifest.model_copy(
                    update={
                        "confirmed_bytes": 9,
                        "total_bytes": 100,
                        "prefix_sha256": hashlib.sha256(b"confirmed").hexdigest(),
                    }
                )
            )
            self.assertEqual(store.progress(str(job_id), "test:1:pdf"), (9, 100))
            self.assertEqual(workspace.partial.read_bytes(), b"confirmed-tail")

    def test_existing_file_is_rehashed_and_content_change_is_not_reused(self):
        with tempfile.TemporaryDirectory() as directory:
            store = FileStore(Path(directory))
            content = b"accepted-file"
            sha = hashlib.sha256(content).hexdigest()
            asset = {"sha256": sha, "size_bytes": len(content), "storage_status": "AVAILABLE"}
            path = store.asset_path(sha)
            path.parent.mkdir(parents=True)
            path.write_bytes(content)
            self.assertTrue(store.available(asset))
            path.write_bytes(b"modified-file")
            self.assertFalse(store.available(asset))
            path.unlink()
            self.assertFalse(store.available(asset))

    def test_reject_path_traversal_as_content_hash(self):
        with self.assertRaises(ValueError):
            FileStore(Path("unused")).asset_path("../../outside")

    def test_reader_prevents_writer_in_another_process(self):
        with tempfile.TemporaryDirectory() as directory:
            store = FileStore(Path(directory))
            content = b"accepted-file"
            sha = hashlib.sha256(content).hexdigest()
            asset = {"sha256": sha, "size_bytes": len(content), "storage_status": "AVAILABLE"}
            path = store.asset_path(sha)
            path.parent.mkdir(parents=True)
            path.write_bytes(content)
            lock = store.root / "locks/assets" / (sha + ".lock")
            code = """
import sys, portalocker
try:
    with portalocker.Lock(sys.argv[1], mode='a+b', timeout=0.1,
                         flags=portalocker.LOCK_EX | portalocker.LOCK_NB):
        pass
except portalocker.exceptions.LockException:
    sys.exit(23)
"""
            with store.open_asset(asset):
                result = subprocess.run(
                    [sys.executable, "-c", code, str(lock)], capture_output=True, timeout=5
                )
                self.assertEqual(result.returncode, 23)
                with store.open_asset(asset):
                    pass  # 两个读取者可以同时持有共享锁。
            result = subprocess.run(
                [sys.executable, "-c", code, str(lock)], capture_output=True, timeout=5
            )
            self.assertEqual(result.returncode, 0)
