"""即时读取实际文件状态，不把准备时的 file_id 当作永久可用保证。"""

from uuid import UUID

from ..books.matching import match_book
from ..books.models import BookMetadata, MatchStatus


def selection_status(books, selection):
    expected = BookMetadata.model_validate(selection["expected"])
    if selection.get("job_id"):
        job_id = UUID(selection["job_id"])
        result = books.get_download(job_id, expected).model_dump(mode="json")
        # file_id 专指已验收的可交付资源；待验收文件仍可用来主动展示真实封面。
        # 通过任务的真实资产关联及磁盘校验判断，不能仅凭进度100%就通知完成。
        result["review_file_ready"] = False
        if result["state"] == "NEEDS_REVIEW":
            job = books.repository.get_job(job_id)
            asset = (
                books.repository.get_asset(job["file_asset_id"]) if job["file_asset_id"] else None
            )
            result["review_file_ready"] = bool(
                asset
                and asset["storage_status"] == "AVAILABLE"
                and asset["review_status"] == "PENDING"
                and asset["format"] == "pdf"
                and books.storage.available(asset)
            )
        return result
    asset = books.repository.get_asset(UUID(selection["file_id"]))
    match = (
        match_book(BookMetadata.model_validate(asset["book_metadata"]), expected) if asset else None
    )
    available = bool(
        asset
        and asset["review_status"] == "ACCEPTED"
        and match.status == MatchStatus.MATCH
        and books.storage.available(asset)
    )
    return {
        "state": "SUCCEEDED" if available else "FAILED",
        "file_id": str(asset["id"]) if available else None,
        "match": match.model_dump(mode="json") if match else None,
        "error": None if available else {"code": "FILE_UNAVAILABLE"},
    }
