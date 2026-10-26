import asyncio
import hashlib
import multiprocessing
import os
import tempfile
import unittest
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import psycopg
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from bookfinder_shop.books.models import (
    BookfinderError,
    BookMetadata,
    Candidate,
    JobState,
    MatchStatus,
    SearchQuery,
    SourceHints,
    SourceRef,
)
from bookfinder_shop.books.repository import BookRepository
from bookfinder_shop.books.search import SearchService
from bookfinder_shop.books.storage import FileStore
from bookfinder_shop.books.tools import BookTools


def create_job_in_process(dsn: str) -> str:
    with ConnectionPool(dsn, min_size=1, max_size=1, open=True) as pool:
        pool.wait(timeout=10)
        source = SourceRef(provider="library", adapter="test", record_id="shared-process")
        return str(BookRepository(pool).create_or_join(source)["id"])


@unittest.skipUnless(os.environ.get("BOOKFINDER_TEST_DSN"), "需要独立 PostgreSQL 测试实例")
class PostgresTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pool = ConnectionPool(
            os.environ["BOOKFINDER_TEST_DSN"],
            min_size=1,
            max_size=16,
            timeout=10,
            open=True,
        )
        cls.pool.wait(timeout=10)
        cls.addClassCleanup(cls.pool.close)
        with cls.pool.connection() as connection:
            database = connection.execute("SELECT current_database()").fetchone()[0]
            if not database.startswith("bookfinder_test_"):
                raise RuntimeError("禁止在非临时测试数据库清理数据")
        cls.repository = BookRepository(cls.pool)
        cls.repository.initialize()

    def setUp(self):
        with self.pool.connection() as connection:
            connection.execute(
                "TRUNCATE bookfinder.file_publications, "
                "bookfinder.download_jobs, bookfinder.file_assets"
            )
        self.source = SourceRef(
            provider="library", adapter="test", record_id="1", hints=SourceHints(format="pdf")
        )


class RepositoryTests(PostgresTestCase):
    def fail(self, job):
        self.assertTrue(
            self.repository.finish_attempt(job["id"], job["lease_token"], state=JobState.FAILED)
        )

    def test_simultaneous_prepare_uses_one_shared_job(self):
        with ThreadPoolExecutor(max_workers=12) as executor:
            rows = list(
                executor.map(lambda _: self.repository.create_or_join(self.source), range(24))
            )
        self.assertEqual(len({row["id"] for row in rows}), 1)

    def test_independent_processes_share_one_job(self):
        with ProcessPoolExecutor(
            max_workers=2, mp_context=multiprocessing.get_context("spawn")
        ) as executor:
            jobs = list(
                executor.map(create_job_in_process, [os.environ["BOOKFINDER_TEST_DSN"]] * 4)
            )
        self.assertEqual(len(set(jobs)), 1)

    def test_simultaneous_retry_and_late_duplicate_share_one_successor(self):
        original = self.repository.create_or_join(self.source)
        self.fail(self.repository.claim())
        self.assertEqual(self.repository.create_or_join(self.source)["id"], original["id"])
        with ThreadPoolExecutor(max_workers=10) as executor:
            rows = list(
                executor.map(
                    lambda _: self.repository.create_or_join(
                        self.source,
                        retry_of_job_id=original["id"],
                    ),
                    range(20),
                )
            )
        self.assertEqual(len({row["id"] for row in rows}), 1)
        self.fail(self.repository.claim())
        late = self.repository.create_or_join(self.source, retry_of_job_id=original["id"])
        self.assertEqual(late["id"], rows[0]["id"])
        self.assertEqual(late["state"], "FAILED")
        with self.assertRaises(BookfinderError):
            self.repository.create_or_join(
                self.source.model_copy(update={"record_id": "different"}),
                retry_of_job_id=original["id"],
            )

    def test_two_workers_claim_different_jobs(self):
        self.repository.create_or_join(self.source)
        self.repository.create_or_join(self.source.model_copy(update={"record_id": "2"}))
        with ThreadPoolExecutor(max_workers=2) as executor:
            rows = list(executor.map(lambda _: self.repository.claim(), range(2)))
        self.assertEqual(len({row["id"] for row in rows}), 2)
        self.assertIsNone(self.repository.claim())

    def test_claim_skips_a_row_locked_by_another_connection(self):
        first = self.repository.create_or_join(self.source)
        second = self.repository.create_or_join(self.source.model_copy(update={"record_id": "2"}))
        with self.pool.connection() as connection:
            connection.execute(
                "SELECT id FROM bookfinder.download_jobs WHERE id=%s FOR UPDATE", (first["id"],)
            )
            with ThreadPoolExecutor(max_workers=1) as executor:
                claimed = executor.submit(self.repository.claim).result(timeout=3)
            self.assertEqual(claimed["id"], second["id"])

    def test_expired_worker_cannot_update_new_lease(self):
        self.repository.create_or_join(self.source)
        old = self.repository.claim()
        self.assertTrue(self.repository.begin_attempt(old["id"], old["lease_token"]))
        with self.pool.connection() as connection:
            connection.execute(
                "UPDATE bookfinder.download_jobs SET lease_expires_at=clock_timestamp()-%s "
                "WHERE id=%s",
                (timedelta(seconds=1), old["id"]),
            )
        current = self.repository.claim()
        self.assertNotEqual(old["lease_token"], current["lease_token"])
        self.assertEqual(current["attempt_count"], 1)
        self.assertFalse(self.repository.renew(old["id"], old["lease_token"]))
        self.assertFalse(self.repository.begin_attempt(old["id"], old["lease_token"]))
        self.assertFalse(
            self.repository.finish_attempt(old["id"], old["lease_token"], state=JobState.FAILED)
        )
        self.assertTrue(self.repository.renew(current["id"], current["lease_token"]))

    def test_attempt_and_deadline_budgets_are_persisted(self):
        self.repository.create_or_join(self.source)
        job = self.repository.claim()
        for _ in range(3):
            self.assertTrue(
                self.repository.begin_attempt(job["id"], job["lease_token"], max_attempts=3)
            )
        self.assertFalse(
            self.repository.begin_attempt(job["id"], job["lease_token"], max_attempts=3)
        )
        with self.pool.connection() as connection:
            connection.execute(
                "UPDATE bookfinder.download_jobs SET deadline_at=clock_timestamp()-%s WHERE id=%s",
                (timedelta(seconds=1), job["id"]),
            )
        self.assertFalse(
            self.repository.begin_attempt(job["id"], job["lease_token"], max_attempts=4)
        )

    def test_future_retries_and_review_jobs_are_not_claimed(self):
        self.repository.create_or_join(self.source)
        job = self.repository.claim()
        self.assertTrue(
            self.repository.finish_attempt(
                job["id"], job["lease_token"], state=JobState.WAITING_RETRY, retry_after_seconds=60
            )
        )
        self.assertIsNone(self.repository.claim())
        with tempfile.TemporaryDirectory() as directory:
            asset_id, _, _ = self.make_asset(FileStore(Path(directory)))
            with self.pool.connection() as connection:
                connection.execute(
                    "UPDATE bookfinder.download_jobs SET state='NEEDS_REVIEW', "
                    "file_asset_id=%s, next_run_at=NULL WHERE id=%s",
                    (asset_id, job["id"]),
                )
            self.assertIsNone(self.repository.claim())

    def test_retry_wait_cannot_extend_beyond_job_deadline(self):
        self.repository.create_or_join(self.source)
        job = self.repository.claim()
        with self.pool.connection() as connection:
            connection.execute(
                "UPDATE bookfinder.download_jobs SET deadline_at=clock_timestamp()-%s WHERE id=%s",
                (timedelta(seconds=1), job["id"]),
            )
        self.repository.finish_attempt(
            job["id"], job["lease_token"], state=JobState.WAITING_RETRY, retry_after_seconds=100
        )
        finalization = self.repository.claim()
        self.assertEqual(finalization["id"], job["id"])
        self.assertFalse(
            self.repository.begin_attempt(finalization["id"], finalization["lease_token"])
        )

    def test_same_content_cannot_be_registered_twice(self):
        with tempfile.TemporaryDirectory() as directory:
            asset_id, _, _ = self.make_asset(FileStore(Path(directory)))
            with self.assertRaises(psycopg.errors.UniqueViolation):
                with self.pool.connection() as connection:
                    connection.execute(
                        """INSERT INTO bookfinder.file_assets
                        (id,sha256,size_bytes,format,storage_status,book_metadata,
                         review_status,review,source_provenance)
                        SELECT %s,sha256,size_bytes,format,storage_status,book_metadata,
                            review_status,review,source_provenance
                        FROM bookfinder.file_assets WHERE id=%s""",
                        (uuid4(), asset_id),
                    )

    def test_schema_rejects_success_without_file_and_lease_without_running(self):
        job = self.repository.create_or_join(self.source)
        with self.assertRaises(psycopg.errors.CheckViolation):
            with self.pool.connection() as connection:
                connection.execute(
                    "UPDATE bookfinder.download_jobs SET state='SUCCEEDED' WHERE id=%s",
                    (job["id"],),
                )
        with self.assertRaises(psycopg.errors.CheckViolation):
            with self.pool.connection() as connection:
                connection.execute(
                    "UPDATE bookfinder.download_jobs SET lease_token=%s, "
                    "lease_expires_at=clock_timestamp() WHERE id=%s",
                    (uuid4(), job["id"]),
                )

    def make_asset(self, store):
        content = b"fixture for previously reviewed file"
        sha = hashlib.sha256(content).hexdigest()
        path = store.asset_path(sha)
        path.parent.mkdir(parents=True)
        path.write_bytes(content)
        asset_id = uuid4()
        metadata = BookMetadata(title="化工原理", edition="第四版", volumes=("上册",), format="pdf")
        with self.pool.connection() as connection:
            connection.execute(
                """INSERT INTO bookfinder.file_assets
                (id,sha256,size_bytes,format,storage_status,book_metadata,review_status,review,source_provenance)
                VALUES (%s,%s,%s,'pdf','AVAILABLE',%s,'ACCEPTED','{}',%s)""",
                (
                    asset_id,
                    sha,
                    len(content),
                    Jsonb(metadata.model_dump(mode="json")),
                    Jsonb(self.source.model_dump(mode="json")),
                ),
            )
        return asset_id, metadata, path

    def test_cache_hit_creates_no_job_and_missing_file_is_not_returned(self):
        with tempfile.TemporaryDirectory() as directory:
            store = FileStore(Path(directory))
            asset_id, metadata, path = self.make_asset(store)
            tools = BookTools(
                SearchService([type("Adapter", (), {"name": "test"})()]), self.repository, store
            )
            candidate = Candidate(metadata=metadata, source=self.source)
            result = tools.prepare_book(candidate, metadata)
            self.assertEqual(result.file_id, asset_id)
            with self.pool.connection() as connection:
                self.assertEqual(
                    connection.execute("SELECT count(*) FROM bookfinder.download_jobs").fetchone()[
                        0
                    ],
                    0,
                )
            path.unlink()
            result = tools.prepare_book(candidate, metadata)
            self.assertIsNotNone(result.job_id)
            self.assertIsNone(result.file_id)

    def test_cached_search_does_not_query_external_sources(self):
        with tempfile.TemporaryDirectory() as directory:
            store = FileStore(Path(directory))
            _, _, path = self.make_asset(store)

            class UnusedAdapter:
                name = "unused"

                async def search(self, query):
                    raise AssertionError("本地文件命中时不应该请求书库")

            tools = BookTools(SearchService([UnusedAdapter()]), self.repository, store)
            result = asyncio.run(
                tools.search_books(SearchQuery(title="化工原理", edition="第四版"))
            )
            self.assertEqual(result.sources[0].source, "file_cache")
            self.assertEqual(len(result.candidates), 1)
            path.unlink()
            with self.assertRaises(BookfinderError):
                tools.prepare_book(result.candidates[0].candidate, BookMetadata(title="化工原理"))

    def test_candidate_mismatch_cannot_mutate_an_existing_download(self):
        job = self.repository.create_or_join(self.source)
        with tempfile.TemporaryDirectory() as directory:
            tools = BookTools(
                SearchService([type("Adapter", (), {"name": "test"})()]),
                self.repository,
                FileStore(Path(directory)),
            )
            with self.assertRaises(BookfinderError):
                tools.prepare_book(
                    Candidate(metadata=BookMetadata(title="教材", edition="1"), source=self.source),
                    BookMetadata(title="教材", edition="2"),
                )
        self.assertEqual(self.repository.get_job(job["id"])["state"], "QUEUED")

    def test_per_call_mismatch_does_not_change_shared_success(self):
        with tempfile.TemporaryDirectory() as directory:
            store = FileStore(Path(directory))
            asset_id, metadata, path = self.make_asset(store)
            job = self.repository.create_or_join(self.source)
            with self.pool.connection() as connection:
                connection.execute(
                    "UPDATE bookfinder.download_jobs SET state='SUCCEEDED', file_asset_id=%s "
                    "WHERE id=%s",
                    (asset_id, job["id"]),
                )
            tools = BookTools(
                SearchService([type("Adapter", (), {"name": "test"})()]), self.repository, store
            )
            a = tools.get_download(job["id"], metadata)
            b = tools.get_download(job["id"], metadata.model_copy(update={"edition": "第三版"}))
            self.assertEqual(a.file_id, asset_id)
            self.assertIsNone(b.file_id)
            self.assertEqual(b.match.status, MatchStatus.MISMATCH)
            self.assertEqual(self.repository.get_job(job["id"])["state"], "SUCCEEDED")
            path.unlink()
            self.assertFalse(tools.get_download(job["id"], metadata).file_available)
            self.assertEqual(self.repository.get_job(job["id"])["state"], "SUCCEEDED")
