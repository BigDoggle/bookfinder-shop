"""售后工具只操作原购买；分享内容留在发送层，不返回给模型。"""

from uuid import UUID

from psycopg.types.json import Jsonb

from .trade import TradeService


class SupportService:
    def __init__(self, repo, books, delivery):
        self.repo, self.books, self.delivery = repo, books, delivery

    def purchase(self, cid, kid):
        row = self.repo.query(
            "SELECT k.* FROM agent.checkouts k JOIN agent.conversations c "
            "ON c.id=k.conversation_id "
            "WHERE k.id=%s AND k.conversation_id=%s AND k.paid_at IS NOT NULL "
            "AND NOT c.paused AND c.deleted_at IS NULL",
            (kid, cid),
            one=True,
        )
        if not row:
            raise ValueError("CHECKOUT_NOT_OWNED")
        return row

    def inspect(self, cid, kid):
        row = self.purchase(cid, kid)
        item = self.repo.item(cid, row["item_id"])
        files = []
        for fid in row["file_ids"]:
            asset = self.books.repository.get_asset(UUID(fid))
            publication = self.delivery.repository.get(UUID(fid)) if self.delivery else None
            files.append(
                {
                    "file_id": fid,
                    "review_status": asset["review_status"] if asset else None,
                    "local_available": bool(asset and self.books.storage.available(asset)),
                    "share_state": publication["share_state"] if publication else None,
                    "expires_at": str(publication["share_expires_at"]) if publication else None,
                }
            )
        return {
            "expected": item["expected"],
            "delivered": row["delivered_at"] is not None,
            "files": files,
            "support": row.get("support_case"),
            "note": "分享登记状态不代表链接仍可访问；客户报告失效可请求重建。",
        }

    def repair(self, cid, kid, seq):
        if self.delivery is None:
            raise ValueError("DELIVERY_UNAVAILABLE")
        # 同一购买串行；数据库消息序号保证重放不重复创建分享。
        lock = self.repo.try_lock("support:" + str(kid))
        if lock is None:
            raise TimeoutError("SUPPORT_BUSY")
        try:
            row = self.purchase(cid, kid)
            from psycopg.rows import dict_row

            with self.repo.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                TradeService.user_message(cur, cid, seq)
            case = row.get("support_case") or {}
            if case.get("repair_state") in {"pending", "unknown"}:
                raise ValueError("SHARE_UNCERTAIN")
            if case.get("repair_seq") == seq:
                if case.get("repair_state") == "done":
                    return {"repaired": True, "reused_operation": True, "delivery_sent": False}
                raise ValueError("SHARE_UNCERTAIN")
            case = {
                **case,
                "kind": "link_unavailable",
                "state": "open",
                "repair_seq": seq,
                "repair_state": "pending",
            }
            self.repo.query(
                "UPDATE agent.checkouts SET support_case=%s WHERE id=%s", (Jsonb(case), kid)
            )
            try:
                for fid in row["file_ids"]:
                    self.delivery.create_share(UUID(fid), force=True)
            except Exception:
                self.repo.query(
                    "UPDATE agent.checkouts SET support_case=%s WHERE id=%s",
                    (Jsonb({**case, "repair_state": "unknown"}), kid),
                )
                raise
            self.repo.query(
                "UPDATE agent.checkouts SET support_case=%s WHERE id=%s",
                (Jsonb({**case, "repair_state": "done"}), kid),
            )
            return {
                "repaired": True,
                "delivery_sent": False,
                "note": "新分享已创建；仍须申请付款核验后的补发。",
            }
        finally:
            self.repo.unlock(lock, "support:" + str(kid))

    def resolve(self, cid, kid, seq):
        self.purchase(cid, kid)
        from psycopg.rows import dict_row

        with self.repo.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            TradeService.user_message(cur, cid, seq)
            cur.execute(
                "UPDATE agent.checkouts SET support_case=support_case || %s "
                "WHERE id=%s AND support_case IS NOT NULL",
                (Jsonb({"state": "resolved", "resolved_seq": seq}), kid),
            )
        return {"recorded": True, "note": "按客户确认记录解决，不代替文件技术验收。"}
