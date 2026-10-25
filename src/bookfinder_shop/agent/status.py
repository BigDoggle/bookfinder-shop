"""即时读取实际文件状态，不把准备时的 file_id 当作永久可用保证。"""

from uuid import UUID

from ..books.matching import match_book
from ..books.models import BookMetadata, MatchStatus


def selection_status(books, selection):
    expected = BookMetadata.model_validate(selection["expected"])
    if selection.get("job_id"):
        return books.get_download(UUID(selection["job_id"]), expected).model_dump(mode="json")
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
