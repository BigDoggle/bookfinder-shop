"""内容验收写入入口；与自动传输检查分开，使用记录版本防止旧结论覆盖。"""

from datetime import UTC, datetime
from uuid import UUID

from .models import BookMetadata, ErrorCode
from .repository import BookRepository
from .storage import FileStore
from .transfer import fail


class ReviewService:
    def __init__(self, repository: BookRepository, storage: FileStore):
        self.repository, self.storage = repository, storage

    def review_file(
        self,
        file_id: UUID,
        *,
        expected_updated_at: datetime,
        verified_metadata: BookMetadata,
        accepted: bool,
        summary: str,
        evidence: tuple[str, ...],
        method: str = "content_review",
    ) -> dict:
        if type(accepted) is not bool:
            raise ValueError("验收结论必须为布尔值")
        if method not in {"content_review", "page_sample"}:
            raise ValueError("未知的验收方式")
        if expected_updated_at.tzinfo is None or not summary.strip() or not evidence:
            raise ValueError("验收需要记录版本、明确结论和证据引用")
        if accepted and not verified_metadata.title:
            raise ValueError("验收通过前必须核实实际书名")
        asset = self.repository.get_asset(file_id)
        if not asset:
            fail(ErrorCode.NOT_FOUND, "文件记录不存在")
        if verified_metadata.format != asset["format"]:
            raise ValueError("验收格式必须与实际格式一致")
        with self.storage.lock("assets", asset["sha256"], timeout=5):
            if not self.storage.verify(asset):
                fail(ErrorCode.INTEGRITY_ERROR, "文件缺失或内容已变化，不能提交验收")
            return self.repository.record_review(
                file_id,
                expected_updated_at,
                verified_metadata.model_dump(mode="json"),
                accepted,
                {
                    "checked_at": datetime.now(UTC).isoformat(),
                    "method": method,
                    "summary": summary.strip(),
                    "evidence": list(evidence),
                },
            )
