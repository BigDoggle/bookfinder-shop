"""真实教材验证；先下载和生成抽查页，待本机验收文件后验证复用。"""

import asyncio
import json
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from bookfinder_shop.books.adapters.zlibrary import ZLibraryAdapter, ZLibraryDownloadSource
from bookfinder_shop.books.models import BookMetadata, MatchStatus, SearchQuery
from bookfinder_shop.books.repository import BookRepository
from bookfinder_shop.books.review import ReviewService
from bookfinder_shop.books.search import SearchService
from bookfinder_shop.books.storage import FileStore
from bookfinder_shop.books.tools import BookTools
from bookfinder_shop.books.transfer import atomic_json
from bookfinder_shop.books.worker import DownloadWorker
from bookfinder_shop.credentials import load_zlibrary_credentials


def main():
    root = Path(__file__).resolve().parents[1]
    resume = os.environ.get("BOOKFINDER_VALIDATION_RESUME_DIR")
    output = (
        (root / resume).resolve() if resume else root / "var/runs/chemical-validation" / uuid4().hex
    )
    if not output.is_relative_to((root / "var/runs/chemical-validation").resolve()):
        raise ValueError("恢复路径必须位于教材验证目录")
    output.mkdir(parents=True, exist_ok=bool(resume))
    atomic_json(output.parent / "latest.json", {"directory": str(output.relative_to(root))})
    credentials = load_zlibrary_credentials(root / ".local/zlibrary-login.dpapi")
    search = SearchService([ZLibraryAdapter(credentials)])
    source = ZLibraryDownloadSource(credentials)
    store = FileStore(output / "storage")
    transfer_logger = logging.getLogger("bookfinder_shop.books.transfer")
    transfer_logger.setLevel(logging.INFO)
    transfer_logger.addHandler(logging.FileHandler(output / "transfer.log", encoding="utf-8"))
    report = {
        "stage": "searching",
        "books": [],
        "checked_at": datetime.now(UTC).isoformat(),
    }

    def save():
        atomic_json(output / "result.json", report)

    save()
    with ConnectionPool(
        os.environ["BOOKFINDER_TEST_DSN"], min_size=1, max_size=10, open=True
    ) as pool:
        pool.wait(timeout=10)
        repository = BookRepository(pool)
        repository.initialize()
        if resume:
            # 临时验证实例随监督进程退出而销毁；恢复它的脱敏作业快照，沿用原 job_id 和磁盘清单。
            # 这只补偿测试设施，不是生产数据库丢失后的自动恢复功能。
            snapshot = json.loads((output / "jobs-checkpoint.json").read_text("utf-8"))
            with pool.connection() as connection:
                for row in snapshot:
                    connection.execute(
                        """INSERT INTO bookfinder.download_jobs
                        (id,resource_key,source,state,attempt_count,deadline_at,created_at,updated_at)
                        VALUES (%s,%s,%s,'QUEUED',%s,
                            clock_timestamp()+interval '2 hours',%s,clock_timestamp())""",
                        (
                            row["id"],
                            row["resource_key"],
                            Jsonb(row["source"]),
                            row["attempt_count"],
                            row["created_at"],
                        ),
                    )
        tools = BookTools(search, repository, store)
        targets = []
        for volume, isbn in (("上册", "9787040592849"), ("下册", "9787040604245")):
            expected = BookMetadata(
                title="化工原理", edition="第四版", volumes=(volume,), isbns=(isbn,), format="pdf"
            )
            found = asyncio.run(tools.search_books(SearchQuery(**expected.model_dump(), limit=10)))
            candidates = [
                hit.candidate for hit in found.candidates if hit.match.status == MatchStatus.MATCH
            ]
            if not candidates:
                report.update(
                    stage="search_failed",
                    failed_volume=volume,
                    sources=[x.model_dump(mode="json") for x in found.sources],
                )
                save()
                return 1
            candidate = candidates[0]
            with ThreadPoolExecutor(max_workers=8) as executor:
                prepared = list(
                    executor.map(
                        lambda _, c=candidate, e=expected: tools.prepare_book(c, e), range(16)
                    )
                )
            identifiers = {item.job_id for item in prepared}
            if len(identifiers) != 1:
                raise RuntimeError("并发请求没有合并到同一任务")
            job_id = prepared[0].job_id
            targets.append((volume, expected, candidate, job_id))
        report["stage"] = "downloading"
        with ThreadPoolExecutor(max_workers=2) as executor:
            pending = []
            while True:
                report["books"] = []
                states = []
                for volume, _, _, job_id in targets:
                    job = repository.get_job(job_id)
                    states.append(job["state"])
                    manifest_path = store.workspace(job_id, job["resource_key"]).manifest_path
                    received = (
                        json.loads(manifest_path.read_text("utf-8")).get("confirmed_bytes", 0)
                        if manifest_path.exists()
                        else 0
                    )
                    report["books"].append(
                        {
                            "volume": volume,
                            "job_id": str(job_id),
                            "state": job["state"],
                            "attempt_count": job["attempt_count"],
                            "received_bytes": received,
                            "error": job["last_error"],
                        }
                    )
                save()
                if "FAILED" in states:
                    report["stage"] = "download_failed"
                    save()
                    return 1
                if all(state == "NEEDS_REVIEW" for state in states):
                    break
                for future in pending:
                    if future.done():
                        future.result()
                pending = [future for future in pending if not future.done()]
                if not pending:
                    for _ in range(2):
                        worker = DownloadWorker(repository, store, {"zlibrary_eapi": source})
                        pending.append(executor.submit(worker.run_once))
                time.sleep(0.5)
        import pypdfium2 as pdfium

        for index, (volume, _, _, job_id) in enumerate(targets):
            job = repository.get_job(job_id)
            asset = repository.get_asset(job["file_asset_id"])
            report["books"][index].update(
                file_id=str(asset["id"]),
                sha256=asset["sha256"],
                size_bytes=asset["size_bytes"],
                updated_at=asset["updated_at"].isoformat(),
            )
            image_dir = output / ("upper" if volume == "上册" else "lower")
            image_dir.mkdir()
            with pdfium.PdfDocument(store.asset_path(asset["sha256"])) as pdf:
                pages = [1, 3, 12, 200, 431 if volume == "上册" else 390]
                for number in pages:
                    page = pdf[number - 1]
                    bitmap = page.render(scale=1.3)
                    bitmap.to_pil().save(image_dir / f"page-{number:04}.png")
                    bitmap.close()
                    page.close()
                report["books"][index]["pages"] = len(pdf)
        report.update(
            stage="awaiting_content_review",
            resolver_calls=source.calls if hasattr(source, "calls") else None,
        )
        save()
        approval = output / "review.json"
        deadline = time.monotonic() + 900
        while not approval.exists():
            if time.monotonic() > deadline:
                return 2
            time.sleep(0.5)
        review_data = json.loads(approval.read_text("utf-8"))
        for index, (volume, _, candidate, job_id) in enumerate(targets):
            asset = repository.get_asset(repository.get_job(job_id)["file_asset_id"])
            instruction = review_data[volume]
            metadata = BookMetadata.model_validate(instruction["verified_metadata"])
            approved = ReviewService(repository, store).review_file(
                asset["id"],
                expected_updated_at=datetime.fromisoformat(report["books"][index]["updated_at"]),
                verified_metadata=metadata,
                accepted=True,
                summary=instruction["summary"],
                evidence=tuple(instruction["evidence"]),
            )
            with ThreadPoolExecutor(max_workers=8) as executor:
                reused = list(
                    executor.map(
                        lambda _, c=candidate, e=metadata: tools.prepare_book(c, e), range(16)
                    )
                )
            if {item.file_id for item in reused} != {asset["id"]}:
                raise RuntimeError("并发复用没有返回同一份文件")
            if any(item.job_id for item in reused):
                raise RuntimeError("复用创建了不必要的下载任务")
            status = tools.get_download(job_id, metadata)
            cached = asyncio.run(tools.search_books(SearchQuery(**metadata.model_dump(), limit=5)))
            exported = store.export(approved, output / f"化工原理_第四版_{volume}.pdf")
            report["books"][index].update(
                state=status.state,
                reused_file_id=str(status.file_id),
                reused_requests=len(reused),
                cache_source=cached.sources[0].source,
                pdf_path=str(exported.relative_to(root)),
            )
        if DownloadWorker(repository, store, {"zlibrary_eapi": source}).run_once() is not None:
            raise RuntimeError("验收完成后仍存在可执行下载任务")
        with pool.connection() as connection:
            report["job_count"] = connection.execute(
                "SELECT count(*) FROM bookfinder.download_jobs"
            ).fetchone()[0]
            report["asset_count"] = connection.execute(
                "SELECT count(*) FROM bookfinder.file_assets"
            ).fetchone()[0]
        report["stage"] = "complete"
        save()
        print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
