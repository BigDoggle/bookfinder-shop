import asyncio
import hashlib
import json
import multiprocessing
import os
import subprocess
import sys
import tempfile
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from uuid import UUID

import test_repository as repository_tests
from psycopg_pool import ConnectionPool
from support_downloads import LocalDownloadSource, file_server

from bookfinder_shop.books.models import (
    BookfinderError,
    BookMetadata,
    Candidate,
    ErrorCode,
    JobState,
    SearchQuery,
)
from bookfinder_shop.books.repository import BookRepository
from bookfinder_shop.books.review import ReviewService
from bookfinder_shop.books.search import SearchService
from bookfinder_shop.books.storage import FileStore
from bookfinder_shop.books.tools import BookTools
from bookfinder_shop.books.transfer import HTTPDownloader
from bookfinder_shop.books.worker import DownloadWorker


def run_worker_process(dsn, directory, url, body):
    with ConnectionPool(dsn, min_size=1, max_size=2, open=True) as pool:
        pool.wait(timeout=10)
        worker = DownloadWorker(
            BookRepository(pool),
            FileStore(Path(directory)),
            {"test": LocalDownloadSource(url, body)},
            lease_seconds=1,
            downloader=HTTPDownloader(allow_local_http=True),
        )
        job_id = worker.run_once()
        return str(job_id) if job_id else None


class WorkerTests(repository_tests.PostgresTestCase):
    def test_independent_workers_serialize_one_account_and_deduplicate(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            file_server(mode="slow") as (url, calls, body),
        ):
            self.repository.create_or_join(self.source)
            self.repository.create_or_join(self.source.model_copy(update={"record_id": "2"}))
            with ProcessPoolExecutor(
                max_workers=2, mp_context=multiprocessing.get_context("spawn")
            ) as executor:
                futures = [
                    executor.submit(
                        run_worker_process, os.environ["BOOKFINDER_TEST_DSN"], directory, url, body
                    )
                    for _ in range(2)
                ]
                ids = [future.result(timeout=15) for future in futures]
            self.assertEqual(len(set(ids)), 2)
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls.peak_active, 1)
            assets = {self.repository.get_job(UUID(job_id))["file_asset_id"] for job_id in ids}
            self.assertEqual(len(assets), 1)

    def test_full_bytes_checkpoint_recovers_without_resolving_url(self):
        with tempfile.TemporaryDirectory() as directory, file_server() as (url, calls, body):
            store = FileStore(Path(directory))
            job = self.repository.create_or_join(self.source)
            workspace = store.workspace(job["id"], job["resource_key"])
            manifest = workspace.load()
            workspace.partial.write_bytes(body)
            workspace.save(
                manifest.model_copy(
                    update={
                        "confirmed_bytes": len(body),
                        "prefix_sha256": hashlib.sha256(body).hexdigest(),
                        "total_bytes": len(body),
                    }
                )
            )
            adapter = LocalDownloadSource(url, body)
            self.make_worker(store, adapter).run_once()
            self.assertEqual(self.repository.get_job(job["id"])["state"], "NEEDS_REVIEW")
            self.assertEqual(adapter.calls, 0)
            self.assertEqual(len(calls), 0)

    def test_review_conflict_and_cli_export_never_overwrite(self):
        with tempfile.TemporaryDirectory() as directory, file_server() as (url, _, body):
            store = FileStore(Path(directory))
            job = self.repository.create_or_join(self.source)
            self.make_worker(store, LocalDownloadSource(url, body)).run_once()
            asset_id = self.repository.get_job(job["id"])["file_asset_id"]
            original = self.repository.get_asset(asset_id)
            accepted = self.approve(store, asset_id)
            with self.assertRaises(BookfinderError) as conflict:
                ReviewService(self.repository, store).review_file(
                    asset_id,
                    expected_updated_at=original["updated_at"],
                    verified_metadata=BookMetadata.model_validate(accepted["book_metadata"]),
                    accepted=False,
                    summary="过时的检查",
                    evidence=("old-review",),
                )
            self.assertEqual(conflict.exception.error.code, ErrorCode.REVIEW_CONFLICT)
            destination = Path(directory) / "readable.pdf"
            environment = dict(
                os.environ, BOOKFINDER_DATABASE_URL=os.environ["BOOKFINDER_TEST_DSN"]
            )
            command = [
                sys.executable,
                "-m",
                "bookfinder_shop.cli",
                "export",
                str(asset_id),
                str(destination),
                "--storage-root",
                directory,
            ]
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                encoding="utf-8",
                env=environment,
                timeout=10,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(destination.read_bytes(), body)
            destination.write_bytes(b"unrelated file")
            result = subprocess.run(command, capture_output=True, env=environment, timeout=10)
            self.assertEqual(result.returncode, 1)
            self.assertEqual(destination.read_bytes(), b"unrelated file")

    def test_cli_prepare_and_status(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            metadata = BookMetadata(title="测试教材", format="pdf")
            request = root / "request.json"
            request.write_text(
                json.dumps(
                    {
                        "candidate": Candidate(metadata=metadata, source=self.source).model_dump(
                            mode="json"
                        ),
                        "expected_book": metadata.model_dump(mode="json"),
                    }
                )
            )
            expected = root / "expected.json"
            expected.write_text(metadata.model_dump_json())
            environment = dict(
                os.environ, BOOKFINDER_DATABASE_URL=os.environ["BOOKFINDER_TEST_DSN"]
            )
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "bookfinder_shop.cli",
                    "prepare",
                    str(request),
                    "--storage-root",
                    directory,
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                env=environment,
                timeout=10,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            job_id = json.loads(result.stdout)["job_id"]
            status = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "bookfinder_shop.cli",
                    "status",
                    job_id,
                    str(expected),
                    "--storage-root",
                    directory,
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                env=environment,
                timeout=10,
            )
            self.assertEqual(status.returncode, 0, status.stderr)
            self.assertEqual(json.loads(status.stdout)["state"], "QUEUED")

    def make_worker(self, store, source, **options):
        return DownloadWorker(
            self.repository,
            store,
            {"test": source},
            downloader=HTTPDownloader(allow_local_http=True, checkpoint_bytes=65536),
            **options,
        )

    def ready_retry(self, job_id):
        with self.pool.connection() as connection:
            connection.execute(
                "UPDATE bookfinder.download_jobs SET next_run_at=clock_timestamp() WHERE id=%s",
                (job_id,),
            )

    def approve(self, store, asset_id):
        asset = self.repository.get_asset(asset_id)
        metadata = BookMetadata(title="测试教材", edition="第四版", format="pdf")
        return ReviewService(self.repository, store).review_file(
            asset_id,
            expected_updated_at=asset["updated_at"],
            verified_metadata=metadata,
            accepted=True,
            summary="测试夹具的人工验收记录",
            evidence=("test-fixture",),
        )

    def test_worker_resume_publish_review_and_file_reuse(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            file_server(mode="cut") as (url, calls, body),
        ):
            store = FileStore(Path(directory))
            adapter = LocalDownloadSource(url, body)
            job = self.repository.create_or_join(self.source)
            worker = self.make_worker(store, adapter)
            worker.run_once()
            self.assertEqual(self.repository.get_job(job["id"])["state"], "WAITING_RETRY")
            self.ready_retry(job["id"])
            worker.run_once()
            done = self.repository.get_job(job["id"])
            self.assertEqual(done["state"], "NEEDS_REVIEW")
            self.assertEqual(done["attempt_count"], 2)
            asset = self.approve(store, done["file_asset_id"])
            tools = BookTools(
                SearchService([type("A", (), {"name": "test"})()]), self.repository, store
            )
            metadata = BookMetadata.model_validate(asset["book_metadata"])
            result = tools.prepare_book(Candidate(metadata=metadata, source=self.source), metadata)
            self.assertEqual(result.file_id, asset["id"])
            self.assertEqual(tools.get_download(job["id"], metadata).state, JobState.SUCCEEDED)
            cached = asyncio.run(
                tools.search_books(SearchQuery(title="测试教材", edition="第四版"))
            )
            self.assertEqual(cached.sources[0].source, "file_cache")
            self.assertEqual(len(calls), 2)
            manifest = store.workspace(job["id"], job["resource_key"]).manifest_path.read_text(
                "utf-8"
            )
            self.assertNotIn("private-", manifest)

    def test_publish_crash_recovers_without_network_or_new_attempt(self):
        class Crash(BaseException):
            pass

        def crash():
            raise Crash()

        with tempfile.TemporaryDirectory() as directory, file_server() as (url, calls, body):
            store = FileStore(Path(directory))
            adapter = LocalDownloadSource(url, body)
            job = self.repository.create_or_join(self.source)
            with self.assertRaises(Crash):
                self.make_worker(store, adapter, before_commit=crash).run_once()
            self.assertEqual(self.repository.get_job(job["id"])["state"], "RUNNING")
            with self.pool.connection() as connection:
                connection.execute(
                    "UPDATE bookfinder.download_jobs SET lease_expires_at=clock_timestamp()-%s "
                    "WHERE id=%s",
                    (timedelta(seconds=1), job["id"]),
                )
            self.make_worker(store, adapter).run_once()
            done = self.repository.get_job(job["id"])
            self.assertEqual(done["state"], "NEEDS_REVIEW")
            self.assertEqual(done["attempt_count"], 1)
            self.assertEqual(adapter.calls, 1)
            self.assertEqual(len(calls), 1)
            self.assertTrue(store.available(self.repository.get_asset(done["file_asset_id"])))

    def test_two_workers_same_resource_download_once(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            file_server(mode="slow") as (url, calls, body),
        ):
            store = FileStore(Path(directory))
            adapter = LocalDownloadSource(url, body)
            with ThreadPoolExecutor(max_workers=6) as executor:
                jobs = list(
                    executor.map(lambda _: self.repository.create_or_join(self.source), range(12))
                )
            self.assertEqual(len({job["id"] for job in jobs}), 1)
            with ThreadPoolExecutor(max_workers=2) as executor:
                list(
                    executor.map(
                        lambda _: self.make_worker(store, adapter, lease_seconds=1).run_once(),
                        range(2),
                    )
                )
            self.assertEqual(len(calls), 1)
            self.assertEqual(self.repository.get_job(jobs[0]["id"])["state"], "NEEDS_REVIEW")

    def test_two_resources_with_same_content_publish_one_asset(self):
        with tempfile.TemporaryDirectory() as directory, file_server() as (url, calls, body):
            store = FileStore(Path(directory))
            adapter = LocalDownloadSource(url, body)
            jobs = [
                self.repository.create_or_join(self.source),
                self.repository.create_or_join(self.source.model_copy(update={"record_id": "2"})),
            ]
            with ThreadPoolExecutor(max_workers=2) as executor:
                list(executor.map(lambda _: self.make_worker(store, adapter).run_once(), range(2)))
            finished = [self.repository.get_job(job["id"]) for job in jobs]
            self.assertEqual(len({job["file_asset_id"] for job in finished}), 1)
            self.assertEqual([job["state"] for job in finished], ["NEEDS_REVIEW"] * 2)
            with self.pool.connection() as connection:
                self.assertEqual(
                    connection.execute("SELECT count(*) FROM bookfinder.file_assets").fetchone()[0],
                    1,
                )
            self.approve(store, finished[0]["file_asset_id"])
            self.assertTrue(
                all(self.repository.get_job(job["id"])["state"] == "SUCCEEDED" for job in jobs)
            )

    def test_cache_completion_race_is_checked_before_network(self):
        with tempfile.TemporaryDirectory() as directory, file_server() as (url, calls, body):
            store = FileStore(Path(directory))
            adapter = LocalDownloadSource(url, body)
            first = self.repository.create_or_join(self.source)
            self.make_worker(store, adapter).run_once()
            self.approve(store, self.repository.get_job(first["id"])["file_asset_id"])
            # 模拟调用方先前已查缓存未命中、随后才创建第二个任务的时序。
            second = self.repository.create_or_join(self.source)
            self.make_worker(store, adapter).run_once()
            self.assertNotEqual(first["id"], second["id"])
            self.assertEqual(self.repository.get_job(second["id"])["attempt_count"], 0)
            self.assertEqual(self.repository.get_job(second["id"])["state"], "SUCCEEDED")
            self.assertEqual(len(calls), 1)

    def test_file_lock_prevents_reclaimed_worker_from_touching_partial(self):
        with tempfile.TemporaryDirectory() as directory, file_server() as (url, calls, body):
            store = FileStore(Path(directory))
            adapter = LocalDownloadSource(url, body)
            job = self.repository.create_or_join(self.source)
            old = self.repository.claim()
            with self.pool.connection() as connection:
                connection.execute(
                    "UPDATE bookfinder.download_jobs SET lease_expires_at=clock_timestamp()-%s "
                    "WHERE id=%s",
                    (timedelta(seconds=1), job["id"]),
                )
            with store.lock("jobs", str(job["id"])):
                self.make_worker(store, adapter).run_once()
            self.assertEqual(len(calls), 0)
            self.assertFalse(
                self.repository.finish_attempt(old["id"], old["lease_token"], state=JobState.FAILED)
            )
            self.ready_retry(job["id"])
            self.make_worker(store, adapter).run_once()
            self.assertEqual(len(calls), 1)

    def test_repeated_source_failure_stops_at_budget(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            file_server(mode="503") as (url, calls, body),
        ):
            store = FileStore(Path(directory))
            adapter = LocalDownloadSource(url, body)
            job = self.repository.create_or_join(self.source)
            worker = self.make_worker(store, adapter, max_attempts=2)
            worker.run_once()
            self.ready_retry(job["id"])
            worker.run_once()
            self.assertEqual(self.repository.get_job(job["id"])["state"], "FAILED")
            self.assertEqual(len(calls), 2)
            self.assertIsNone(worker.run_once())
