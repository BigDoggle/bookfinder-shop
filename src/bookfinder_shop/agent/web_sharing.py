"""网页对话在确认和验收之后直接附上真实网盘链接。"""

import time
from uuid import UUID

from ..books.bdpan import DeliveryError
from .status import confirmed_files


class WebSharing:
    def __init__(self, repository, books, delivery, telemetry):
        self.repo, self.books = repository, books
        self.delivery, self.telemetry = delivery, telemetry

    def files(self, item):
        if item["web_share_revision"] == item["revision"]:
            return []
        return [UUID(fid) for fid in confirmed_files(self.books, item)]

    def compose(self, cid, seq):
        texts, handled = [], []
        for item in self.repo.items(cid):
            files = self.files(item)
            if not files:
                continue
            if self.repo.latest(cid) > seq:
                break
            title = item["expected"].get("title") or "你找的书"
            try:
                shares = [self.share(fid) for fid in files]
            except DeliveryError as exc:
                self.telemetry.emit(
                    "web_share.failed",
                    level="ERROR",
                    conversation_id=cid,
                    item_id=str(item["id"]),
                    code=exc.code,
                )
                texts.append(f"《{title}》找到了，暂时无法提供链接。")
                handled.append((item, []))
                continue
            lines = [f"这是《{title}》的网盘链接："]
            for share in shares:
                if len(shares) > 1 and share.get("file_name"):
                    lines.append(share["file_name"])
                lines.append(share["share_url"])
                if share.get("extraction_code"):
                    lines.append("提取码：" + share["extraction_code"])
            texts.append("\n".join(lines))
            handled.append((item, files))
        return "\n\n".join(texts), handled

    def share(self, file_id):
        if self.delivery is None:
            raise DeliveryError("DELIVERY_UNAVAILABLE", "未配置网盘分享")
        try:
            return self.delivery.create_share(file_id)
        except DeliveryError as exc:
            # 副作用结果不确定时由发布模块阻止重建，仅重试明确可重试的错误。
            if not exc.retryable:
                raise
            time.sleep(1)
        return self.delivery.create_share(file_id)
