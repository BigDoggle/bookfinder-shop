"""PostgreSQL 短事务；文件与网络操作必须放在此层之外。"""

from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import datetime, timedelta
from importlib.resources import files
from typing import Protocol
from uuid import UUID, uuid4

from psycopg import Connection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .models import BookfinderError, ErrorCode, JobState, SourceRef, ToolError

ACTIVE = ("QUEUED", "RUNNING", "WAITING_RETRY", "NEEDS_REVIEW")


class ConnectionProvider(Protocol):
    def connection(self) -> AbstractContextManager[Connection]: ...


class BookRepository:
    def __init__(self, pool: ConnectionProvider):
        self.pool = pool

    def initialize(self) -> None:
        with self.pool.connection() as connection:
            # 防止两个首次启动的进程同时建表；后续结构升级另用迁移文件。
            connection.execute("SELECT pg_advisory_xact_lock(836157201)")
            for name in ("001_initial.sql", "002_publications.sql"):
                sql = files("bookfinder_shop").joinpath("books/migrations", name).read_text("utf-8")
                connection.execute(sql, prepare=False)

    def get_job(self, job_id: UUID) -> dict:
        with (
            self.pool.connection() as connection,
            connection.cursor(row_factory=dict_row) as cursor,
        ):
            row = cursor.execute(
                "SELECT * FROM bookfinder.download_jobs WHERE id=%s", (job_id,)
            ).fetchone()
        if row is None:
            raise BookfinderError(ToolError(code=ErrorCode.NOT_FOUND, message="下载任务不存在"))
        return row

    def get_asset(self, asset_id: UUID) -> dict | None:
        with (
            self.pool.connection() as connection,
            connection.cursor(row_factory=dict_row) as cursor,
        ):
            return cursor.execute(
                "SELECT * FROM bookfinder.file_assets WHERE id=%s", (asset_id,)
            ).fetchone()

    def resource_assets(self, resource_key: str) -> list[dict]:
        with (
            self.pool.connection() as connection,
            connection.cursor(row_factory=dict_row) as cursor,
        ):
            return cursor.execute(
                """SELECT DISTINCT asset.* FROM bookfinder.file_assets AS asset
                JOIN bookfinder.download_jobs AS job ON job.file_asset_id=asset.id
                WHERE job.resource_key=%s AND asset.storage_status='AVAILABLE'
                    AND asset.review_status='ACCEPTED'""",
                (resource_key,),
            ).fetchall()

    def _owned_job(self, cursor, job_id: UUID, token: UUID) -> dict:
        job = cursor.execute(
            """SELECT * FROM bookfinder.download_jobs
            WHERE id=%s AND state='RUNNING' AND lease_token=%s
                AND lease_expires_at>clock_timestamp() FOR UPDATE""",
            (job_id, token),
        ).fetchone()
        if not job:
            raise BookfinderError(
                ToolError(code=ErrorCode.LEASE_LOST, message="下载任务执行凭证已失效")
            )
        return job

    def publish_file(
        self, job_id: UUID, token: UUID, result: dict, publish: Callable[[], None]
    ) -> dict:
        """调用者已持资产独占锁、完成哈希核验；事务内只做改名和记录更新。"""
        if result.get("review_status") != "PENDING":
            raise ValueError("发布仅登记文件检查结果，内容验收必须走独立入口")
        with (
            self.pool.connection() as connection,
            connection.cursor(row_factory=dict_row) as cursor,
        ):
            self._owned_job(cursor, job_id, token)
            asset = cursor.execute(
                "SELECT * FROM bookfinder.file_assets WHERE sha256=%s FOR UPDATE",
                (result["sha256"],),
            ).fetchone()
            publish()
            if asset:
                asset = cursor.execute(
                    """UPDATE bookfinder.file_assets
                    SET storage_status='AVAILABLE', updated_at=clock_timestamp()
                    WHERE id=%s RETURNING *""",
                    (asset["id"],),
                ).fetchone()
            else:
                asset = cursor.execute(
                    """INSERT INTO bookfinder.file_assets
                    (id,sha256,size_bytes,format,storage_status,book_metadata,review_status,review,source_provenance)
                    VALUES (%s,%s,%s,%s,'AVAILABLE',%s,%s,%s,%s) RETURNING *""",
                    (
                        UUID(result["id"]),
                        result["sha256"],
                        result["size_bytes"],
                        result["format"],
                        Jsonb(result["book_metadata"]),
                        result["review_status"],
                        Jsonb(result["review"]),
                        Jsonb(result["source_provenance"]),
                    ),
                ).fetchone()
            state = {"PENDING": "NEEDS_REVIEW", "ACCEPTED": "SUCCEEDED", "REJECTED": "FAILED"}[
                asset["review_status"]
            ]
            error = (
                Jsonb({"code": "CONTENT_REJECTED", "message": "该文件未通过内容验收"})
                if state == "FAILED"
                else None
            )
            cursor.execute(
                """UPDATE bookfinder.download_jobs SET state=%s,file_asset_id=%s,
                lease_token=NULL,lease_expires_at=NULL,next_run_at=NULL,last_error=%s,updated_at=clock_timestamp()
                WHERE id=%s""",
                (state, asset["id"], error, job_id),
            )
            return asset

    def attach_asset(self, job_id: UUID, token: UUID, asset_id: UUID) -> bool:
        with (
            self.pool.connection() as connection,
            connection.cursor(row_factory=dict_row) as cursor,
        ):
            self._owned_job(cursor, job_id, token)
            asset = cursor.execute(
                """SELECT id FROM bookfinder.file_assets
                WHERE id=%s AND review_status='ACCEPTED' AND storage_status='AVAILABLE'
                FOR SHARE""",
                (asset_id,),
            ).fetchone()
            if not asset:
                return False
            cursor.execute(
                """UPDATE bookfinder.download_jobs SET state='SUCCEEDED',file_asset_id=%s,
                lease_token=NULL,lease_expires_at=NULL,next_run_at=NULL,last_error=NULL,updated_at=clock_timestamp()
                WHERE id=%s""",
                (asset_id, job_id),
            )
            return True

    def record_review(
        self,
        asset_id: UUID,
        expected_updated_at: datetime,
        metadata: dict,
        accepted: bool,
        review: dict,
    ) -> dict:
        with (
            self.pool.connection() as connection,
            connection.cursor(row_factory=dict_row) as cursor,
        ):
            asset = cursor.execute(
                "SELECT * FROM bookfinder.file_assets WHERE id=%s FOR UPDATE", (asset_id,)
            ).fetchone()
            if (
                not asset
                or asset["updated_at"] != expected_updated_at
                or asset["storage_status"] != "AVAILABLE"
            ):
                raise BookfinderError(
                    ToolError(
                        code=ErrorCode.REVIEW_CONFLICT,
                        message="文件记录已变化，请重新核对后提交验收",
                    )
                )
            if asset["review_status"] != "PENDING":
                raise BookfinderError(
                    ToolError(code=ErrorCode.REVIEW_CONFLICT, message="文件已有验收结论，不能覆盖")
                )
            # 只结束等待这份文件的人工检查任务，不接管其他仍在执行的 worker。
            jobs = cursor.execute(
                """SELECT id FROM bookfinder.download_jobs
                WHERE file_asset_id=%s AND state='NEEDS_REVIEW' ORDER BY id FOR UPDATE""",
                (asset_id,),
            ).fetchall()
            asset = cursor.execute(
                """UPDATE bookfinder.file_assets
                SET review_status=%s,book_metadata=%s,review=%s,updated_at=clock_timestamp()
                WHERE id=%s RETURNING *""",
                (
                    "ACCEPTED" if accepted else "REJECTED",
                    Jsonb(metadata),
                    Jsonb(review),
                    asset_id,
                ),
            ).fetchone()
            error = (
                None
                if accepted
                else Jsonb({"code": "CONTENT_REJECTED", "message": "文件未通过阅读验收"})
            )
            for job in jobs:
                cursor.execute(
                    """UPDATE bookfinder.download_jobs SET state=%s,last_error=%s,
                    updated_at=clock_timestamp() WHERE id=%s""",
                    (
                        "SUCCEEDED" if accepted else "FAILED",
                        error,
                        job["id"],
                    ),
                )
            return asset

    def defer_claim(self, job_id: UUID, token: UUID) -> None:
        with self.pool.connection() as connection:
            connection.execute(
                """UPDATE bookfinder.download_jobs
                SET state='WAITING_RETRY',
                    next_run_at=LEAST(deadline_at,clock_timestamp()+interval '1 second'),
                    lease_token=NULL,lease_expires_at=NULL,updated_at=clock_timestamp()
                WHERE id=%s AND state='RUNNING' AND lease_token=%s
                    AND lease_expires_at>clock_timestamp()""",
                (job_id, token),
            )

    def accepted_assets(self, file_format: str | None) -> list[dict]:
        with (
            self.pool.connection() as connection,
            connection.cursor(row_factory=dict_row) as cursor,
        ):
            return cursor.execute(
                """
                SELECT * FROM bookfinder.file_assets
                WHERE storage_status='AVAILABLE' AND review_status='ACCEPTED'
                    AND (%s::text IS NULL OR format=%s)
                ORDER BY last_accessed_at DESC NULLS LAST, id
            """,
                (file_format, file_format),
            ).fetchall()

    def touch_asset(self, asset_id: UUID) -> None:
        with self.pool.connection() as connection:
            connection.execute(
                """UPDATE bookfinder.file_assets
                SET last_accessed_at=clock_timestamp(), updated_at=clock_timestamp()
                WHERE id=%s AND storage_status='AVAILABLE'""",
                (asset_id,),
            )

    def create_or_join(
        self,
        source: SourceRef,
        *,
        retry_of_job_id: UUID | None = None,
        deadline_seconds: int = 1800,
    ) -> dict:
        if not 1 <= deadline_seconds <= 86400:
            raise ValueError("任务预算必须在 1 秒至 1 天之间")
        # READ COMMITTED 下冲突结束后重新查询，避免依赖一次 SELECT 的旧快照。
        for _ in range(4):
            with (
                self.pool.connection() as connection,
                connection.cursor(row_factory=dict_row) as cursor,
            ):
                if retry_of_job_id:
                    parent = cursor.execute(
                        """SELECT * FROM bookfinder.download_jobs
                        WHERE id=%s FOR UPDATE""",
                        (retry_of_job_id,),
                    ).fetchone()
                    if (
                        not parent
                        or parent["state"] != "FAILED"
                        or parent["resource_key"] != source.resource_key
                    ):
                        raise BookfinderError(
                            ToolError(
                                code=ErrorCode.INVALID_RETRY, message="只能重试同一资源的失败任务"
                            )
                        )
                    child = cursor.execute(
                        """SELECT * FROM bookfinder.download_jobs
                        WHERE retry_of_job_id=%s""",
                        (retry_of_job_id,),
                    ).fetchone()
                    if child:
                        return child
                row = cursor.execute(
                    """SELECT * FROM bookfinder.download_jobs
                    WHERE resource_key=%s ORDER BY created_at DESC, id DESC LIMIT 1""",
                    (source.resource_key,),
                ).fetchone()
                if row and (
                    row["state"] in ACTIVE
                    or (not retry_of_job_id and row["state"] in {"FAILED", "CANCELLED"})
                ):
                    return row
                created = cursor.execute(
                    """INSERT INTO bookfinder.download_jobs
                    (id, resource_key, retry_of_job_id, source, state, deadline_at)
                    VALUES (%s,%s,%s,%s,'QUEUED',clock_timestamp()+%s)
                    ON CONFLICT DO NOTHING RETURNING *""",
                    (
                        uuid4(),
                        source.resource_key,
                        retry_of_job_id,
                        Jsonb(source.model_dump(mode="json")),
                        timedelta(seconds=deadline_seconds),
                    ),
                ).fetchone()
                if created:
                    return created
        raise BookfinderError(
            ToolError(code=ErrorCode.BUSY, message="任务正在并发更新，请稍后重试", retryable=True)
        )

    def claim(self, *, lease_seconds: int = 60) -> dict | None:
        if not 1 <= lease_seconds <= 3600:
            raise ValueError("执行凭证有效期必须在 1～3600 秒之间")
        with (
            self.pool.connection() as connection,
            connection.cursor(row_factory=dict_row) as cursor,
        ):
            return cursor.execute(
                """
                WITH picked AS (
                    SELECT id FROM bookfinder.download_jobs
                    WHERE state='QUEUED'
                        OR (state='WAITING_RETRY' AND next_run_at<=clock_timestamp())
                        OR (state='RUNNING' AND lease_expires_at<=clock_timestamp())
                    ORDER BY created_at, id LIMIT 1 FOR UPDATE SKIP LOCKED
                )
                UPDATE bookfinder.download_jobs AS job
                SET state='RUNNING', lease_token=%s,
                    lease_expires_at=clock_timestamp()+%s,
                    next_run_at=NULL, updated_at=clock_timestamp()
                FROM picked WHERE job.id=picked.id RETURNING job.*
            """,
                (uuid4(), timedelta(seconds=lease_seconds)),
            ).fetchone()

    def renew(self, job_id: UUID, token: UUID, *, lease_seconds: int = 60) -> bool:
        if not 1 <= lease_seconds <= 3600:
            raise ValueError("执行凭证有效期必须在 1～3600 秒之间")
        with self.pool.connection() as connection:
            return (
                connection.execute(
                    """UPDATE bookfinder.download_jobs
                SET lease_expires_at=clock_timestamp()+%s, updated_at=clock_timestamp()
                WHERE id=%s AND state='RUNNING' AND lease_token=%s
                    AND lease_expires_at>clock_timestamp()""",
                    (timedelta(seconds=lease_seconds), job_id, token),
                ).rowcount
                == 1
            )

    def begin_attempt(self, job_id: UUID, token: UUID, *, max_attempts: int = 3) -> bool:
        if not 1 <= max_attempts <= 10:
            raise ValueError("网络尝试次数必须在 1～10 之间")
        with self.pool.connection() as connection:
            return (
                connection.execute(
                    """UPDATE bookfinder.download_jobs
                SET attempt_count=attempt_count+1, updated_at=clock_timestamp()
                WHERE id=%s AND state='RUNNING' AND lease_token=%s
                    AND lease_expires_at>clock_timestamp() AND deadline_at>clock_timestamp()
                    AND attempt_count<%s""",
                    (job_id, token, max_attempts),
                ).rowcount
                == 1
            )

    def finish_attempt(
        self,
        job_id: UUID,
        token: UUID,
        *,
        state: JobState,
        error: ToolError | None = None,
        retry_after_seconds: int | None = None,
    ) -> bool:
        # 成功和人工检查必须经过文件发布事务，此入口不能伪造成功。
        if state not in {JobState.WAITING_RETRY, JobState.FAILED, JobState.CANCELLED}:
            raise ValueError("此入口只结束失败或取消的执行")
        if state == JobState.WAITING_RETRY and (
            retry_after_seconds is None or retry_after_seconds < 0
        ):
            raise ValueError("等待重试必须提供非负等待秒数")
        if state != JobState.WAITING_RETRY and retry_after_seconds is not None:
            raise ValueError("只有等待重试状态可以安排下一次执行时间")
        with self.pool.connection() as connection:
            return (
                connection.execute(
                    """UPDATE bookfinder.download_jobs
                SET state=%s, last_error=%s, lease_token=NULL, lease_expires_at=NULL,
                    next_run_at=CASE WHEN %s::integer IS NULL THEN NULL
                        ELSE LEAST(deadline_at, clock_timestamp()+%s) END,
                    updated_at=clock_timestamp()
                WHERE id=%s AND state='RUNNING' AND lease_token=%s
                    AND lease_expires_at>clock_timestamp()""",
                    (
                        state.value,
                        Jsonb(error.model_dump(mode="json")) if error else None,
                        retry_after_seconds,
                        timedelta(seconds=retry_after_seconds or 0),
                        job_id,
                        token,
                    ),
                ).rowcount
                == 1
            )
