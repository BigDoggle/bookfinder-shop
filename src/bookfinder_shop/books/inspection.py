"""检查文件事实；结构可解析不等于版次与正文已经验收。"""

import hashlib
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from pypdf import PdfReader
from pypdf.errors import PyPdfError

from .models import BookMetadata, ErrorCode, SourceHints, SourceRef
from .transfer import fail


def inspect_pdf(path: Path, hints: SourceHints, source: SourceRef) -> dict:
    try:
        size = path.stat().st_size
        with path.open("rb") as content:
            sha = hashlib.file_digest(content, "sha256").hexdigest()
            content.seek(0)
            md5 = hashlib.file_digest(content, "md5").hexdigest()
            content.seek(0)
            header = content.read(1024).lstrip()
            content.seek(max(0, size - 8192))
            ending = content.read()
        if not header.startswith(b"%PDF-") or b"%%EOF" not in ending:
            fail(ErrorCode.INVALID_FILE, "不是可检查的完整 PDF")
        if hints.size_bytes and size != hints.size_bytes:
            fail(ErrorCode.INTEGRITY_ERROR, "文件实际大小与来源不符")
        if hints.md5 and md5 != hints.md5:
            fail(ErrorCode.INTEGRITY_ERROR, "文件内容指纹与来源不符")
        reader = PdfReader(path, strict=False)
        if reader.is_encrypted or not len(reader.pages):
            fail(ErrorCode.INVALID_FILE, "PDF 加密或没有可阅读页面")
        for page in reader.pages:
            if float(page.mediabox.width) <= 0 or float(page.mediabox.height) <= 0:
                fail(ErrorCode.INVALID_FILE, "PDF 包含无效页面")
        pages = len(reader.pages)
    except (OSError, ValueError, PyPdfError):
        fail(ErrorCode.INVALID_FILE, "无法解析 PDF 文件")
    return {
        "id": str(uuid4()),
        "sha256": sha,
        "size_bytes": size,
        "format": "pdf",
        "book_metadata": BookMetadata(format="pdf").model_dump(mode="json"),
        "review_status": "PENDING",
        "review": {
            "checked_at": datetime.now(UTC).isoformat(),
            "method": "pdf_structure",
            "summary": "文件长度、指纹、PDF 结构已核对，等待内容验收",
            "evidence": {"pages": pages, "md5": md5},
        },
        "source_provenance": source.model_dump(mode="json"),
    }
