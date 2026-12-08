"""结算协调：真实资源与分享、模拟支付、客户消息分别保存并在发送前核对。"""

import hashlib
import json
import threading
from uuid import UUID, uuid5

import portalocker
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from ..books.bdpan import DeliveryError
from .status import confirmed_files


class CheckoutUnavailable(ValueError):
    pass


def payment_route(channel):
    """当前工作台页面是店主测试路线。淘宝、拼多多等后续接入都按正式付款处理。"""
    return "owner_test" if channel == "console" else "formal"


def selection_key(item):
    parts = [
        {k: entry.get(k) for k in ("candidate_id", "job_id", "file_id", "expected")}
        for entry in item["selections"]
    ]
    return hashlib.sha256(
        json.dumps(
            sorted(parts, key=lambda x: x["candidate_id"]), sort_keys=True, default=str
        ).encode()
    ).hexdigest()


def checkout_views(repository, cid):
    # 上下文和调试接口只有状态，不含链接、提取码或远端路径。
    items = {str(x["id"]): x for x in repository.items(cid)}
    views = []
    for row in repository.query(
        "SELECT * FROM agent.checkouts WHERE conversation_id=%s ORDER BY created_at", (cid,)
    ):
        item = items.get(str(row["item_id"]))
        if (
            not item
            or item["cancelled"]
            or item["revision"] != row["revision"]
            or selection_key(item) != row["selection_key"]
        ):
            continue
        real_payment_valid = (
            row["payment_kind"] == "simulated"
            and repository.conversation(cid)["channel"] == "console"
        )
        if row["payment_kind"] and row["payment_kind"] != "simulated":
            from ..channels.commerce import commerce_for

            real_payment_valid = commerce_for(
                repository, repository.conversation(cid)["channel"]
            ).verified(row["id"])
        stage = (
            "delivered"
            if row["delivered_at"]
            else "paid"
            if row["paid_at"] and real_payment_valid
            else "payment_review"
            if row["paid_at"]
            else "awaiting_payment"
            if row["ready_at"]
            else "blocked"
            if row["attempts"] >= 3
            else "preparing"
        )
        views.append(
            {
                "id": str(row["id"]),
                "item_id": str(row["item_id"]),
                "revision": row["revision"],
                "title": item["expected"].get("title"),
                "stage": stage,
                "quantity": 1,
                "payment_kind": row["payment_kind"],
                "last_error": row["last_error"],
                "support_case": row.get("support_case"),
                "resend_pending": row.get("resend_seq", 0) > row.get("last_resend_seq", 0),
            }
        )
    return views


class ShoppingCoordinator:
    def __init__(self, repository, books, delivery, telemetry, settings):
        self.repo, self.books, self.delivery = repository, books, delivery
        self.telemetry, self.settings = telemetry, settings
        self.stopped = threading.Event()

    def files(self, item):
        """确认、验收、分册齐全、实际文件可用都成立才进入结算。"""
        return confirmed_files(self.books, item)

    def current(self, cid, checkout):
        self.repo.conversation(cid)
        item = self.repo.item(cid, checkout["item_id"])
        if (
            item["revision"] != checkout["revision"]
            or selection_key(item) != checkout["selection_key"]
        ):
            raise CheckoutUnavailable("CHECKOUT_STALE")
        if self.files(item) != checkout["file_ids"]:
            raise CheckoutUnavailable("CHECKOUT_RESOURCE_UNAVAILABLE")
        return item

    def views(self, cid):
        return checkout_views(self.repo, cid)

    def sync(self):
        if self.delivery is None:
            return
        cursor = UUID(int=0)
        while not self.stopped.is_set():
            items = self.repo.query(
                "SELECT i.* FROM agent.items i JOIN "
                "agent.conversations c ON c.id=i.conversation_id "
                "WHERE c.deleted_at IS NULL AND NOT c.paused AND NOT i.cancelled "
                "AND i.confirmed IS NOT NULL AND i.selections<>'[]'::jsonb "
                "AND i.id>%s ORDER BY i.id LIMIT 50",
                (cursor,),
            )
            if not items:
                return
            for item in items:
                if self.stopped.is_set():
                    return
                try:
                    self.prepare(item)
                except (LookupError, CheckoutUnavailable, portalocker.exceptions.LockException):
                    # 取消、删除、改版等并发变化正常失效，不能继续通知旧事项。
                    continue
            cursor = items[-1]["id"]

    def prepare(self, item):
        cid = item["conversation_id"]
        key = selection_key(item)
        checkout = self.repo.query(
            "SELECT * FROM agent.checkouts WHERE item_id=%s AND revision=%s AND selection_key=%s",
            (item["id"], item["revision"], key),
            one=True,
        )
        if (
            checkout
            and checkout["delivered_at"]
            and checkout["resend_seq"] <= checkout["last_resend_seq"]
        ):
            return
        files = checkout["file_ids"] if checkout and checkout["ready_at"] else self.files(item)
        if not files:
            return
        if not checkout:
            checkout = self.repo.query(
                "INSERT INTO "
                "agent.checkouts(id,conversation_id,item_id,revision,selection_key,file_ids) "
                "VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT(item_id,revision,selection_key) "
                "DO UPDATE SET item_id=excluded.item_id RETURNING *",
                (
                    uuid5(item["id"], str(item["revision"]) + key),
                    cid,
                    item["id"],
                    item["revision"],
                    key,
                    Jsonb(files),
                ),
                one=True,
            )
        if not checkout["ready_at"]:
            # 单节点多进程也只允许一个执行者处理同一结算，不用长数据库事务包网络请求。
            with self.books.storage.lock("jobs", "checkout-" + str(checkout["id"]), timeout=0.1):
                claimed = self.repo.query(
                    "UPDATE agent.checkouts SET attempts=attempts+1,last_error=NULL "
                    "WHERE id=%s AND ready_at IS NULL AND attempts<3 "
                    "AND (retry_at IS NULL OR retry_at<=now()) RETURNING *",
                    (checkout["id"],),
                    one=True,
                )
                if not claimed:
                    return
                try:
                    self.current(cid, claimed)
                    for fid in files:
                        if self.stopped.is_set():
                            return
                        self.delivery.create_share(UUID(fid))
                    self.current(cid, claimed)
                    self.repo.query(
                        "UPDATE agent.checkouts SET "
                        "ready_at=now(),retry_at=NULL,last_error=NULL WHERE id=%s",
                        (checkout["id"],),
                    )
                    self.telemetry.emit(
                        "checkout.ready", conversation_id=cid, checkout_id=str(checkout["id"])
                    )
                except DeliveryError as exc:
                    self.repo.query(
                        "UPDATE agent.checkouts SET last_error=%s,attempts=CASE WHEN %s "
                        "THEN attempts ELSE 3 END,retry_at=now()+interval '30 seconds' WHERE id=%s",
                        (exc.code, exc.retryable, checkout["id"]),
                    )
                    self.telemetry.emit(
                        "checkout.failed",
                        conversation_id=cid,
                        level="ERROR" if not exc.retryable else "WARNING",
                        checkout_id=str(checkout["id"]),
                        code=exc.code,
                        retryable=exc.retryable,
                    )
                    return
        # 稳定事件键兼顾防重复催付与付款后崩溃恢复，不包含分享链接。
        self.notify(checkout)

    def notify(self, checkout, *, formal_verified=None):
        channel = self.repo.conversation(checkout["conversation_id"])["channel"]
        if channel == "xianyu" and formal_verified is None:
            # 真实通道先查订单，再决定催付或交付，不抢先发一条“请付款”。
            return None
        paid = bool(checkout["paid_at"]) if formal_verified is None else formal_verified
        real = channel == "xianyu" and paid
        return self.repo.receive(
            checkout["conversation_id"],
            ("checkout-paid:" if paid else "checkout-ready:")
            + str(checkout["id"])
            + (
                ":" + str(checkout["resend_seq"])
                if checkout.get("resend_seq", 0) > checkout.get("last_resend_seq", 0)
                else ""
            ),
            json.dumps(
                {
                    "checkout_id": str(checkout["id"]),
                    "event": "platform_payment_verified"
                    if real
                    else "simulated_payment_verified"
                    if paid
                    else "awaiting_payment",
                    "note": "平台订单已核验付款；发送层会再次核验并附加真实链接"
                    if real
                    else "店主确认模拟付款；链接由发送层附加"
                    if paid
                    else "分享已就绪。由你判断之前有没有提醒客户拍下："
                    "提醒过就把 CustomerReply.send 设为 false，不要再发；"
                    "还没有就只提醒一次。不能声称已收款。",
                },
                ensure_ascii=False,
            ),
            "result",
        )

    def simulate_payment(self, cid, checkout_id):
        if not self.settings.simulated_payment:
            raise CheckoutUnavailable("SIMULATED_PAYMENT_DISABLED")
        # 模拟付款只属于店主测试页。正式渠道即使开着这个开关也不能记一笔测试收款。
        if payment_route(self.repo.conversation(cid)["channel"]) != "owner_test":
            raise CheckoutUnavailable("FORMAL_ROUTE")
        # 标记支付前复核实物事实；短事务内再核对版本，避免跨需求版本沿用付款。
        row = self.repo.query(
            "SELECT * FROM agent.checkouts WHERE id=%s AND conversation_id=%s",
            (checkout_id, cid),
            one=True,
        )
        if not row or not row["ready_at"]:
            raise CheckoutUnavailable("CHECKOUT_NOT_READY")
        self.current(cid, row)
        with self.repo.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            conversation = cur.execute(
                "SELECT * FROM agent.conversations WHERE id=%s FOR UPDATE", (cid,)
            ).fetchone()
            item = cur.execute(
                "SELECT * FROM agent.items WHERE id=%s FOR UPDATE", (row["item_id"],)
            ).fetchone()
            if (
                conversation["deleted_at"]
                or conversation["paused"]
                or item["cancelled"]
                or item["revision"] != row["revision"]
                or selection_key(item) != row["selection_key"]
            ):
                raise CheckoutUnavailable("CHECKOUT_STALE_OR_PAUSED")
            cur.execute(
                "UPDATE agent.checkouts SET "
                "paid_at=COALESCE(paid_at,now()),payment_kind='simulated' WHERE id=%s",
                (checkout_id,),
            )
        self.repo.receive(
            cid,
            "checkout-paid:" + str(checkout_id),
            json.dumps(
                {
                    "checkout_id": str(checkout_id),
                    "event": "simulated_payment_verified",
                    "note": "店主已确认模拟付款；发送层会核验并附加真实分享，不能猜测链接。",
                },
                ensure_ascii=False,
            ),
            "result",
        )
        self.telemetry.emit(
            "checkout.simulated_paid", conversation_id=cid, checkout_id=str(checkout_id)
        )

    def delivery_message(self, cid, authorization_seq=None):
        channel = self.repo.conversation(cid)["channel"]
        if channel != "xianyu" and (channel != "console" or not self.settings.simulated_payment):
            return "", []
        rows = self.repo.query(
            "SELECT * FROM agent.checkouts WHERE conversation_id=%s AND paid_at IS NOT NULL "
            "AND ready_at IS NOT NULL AND (delivered_at IS NULL OR "
            "resend_seq>last_resend_seq) ORDER BY created_at",
            (cid,),
        )
        text, ids = [], []
        for row in rows:
            if (
                channel != "console"
                and not row["delivered_at"]
                and (
                    not row["delivery_requested_seq"]
                    or (
                        authorization_seq is not None
                        and row["delivery_requested_seq"] != authorization_seq
                    )
                )
            ):
                continue
            if channel == "xianyu":
                from ..channels.commerce import commerce_for

                if not commerce_for(self.repo, channel).verified(row["id"]):
                    continue
            elif row["payment_kind"] != "simulated":
                continue
            try:
                item = self.current(cid, row)
            except (CheckoutUnavailable, LookupError):
                continue
            if self.delivery is None:
                raise CheckoutUnavailable("DELIVERY_UNAVAILABLE")
            lines = ["这是《" + item["expected"].get("title", "您要的书") + "》的网盘链接："]
            for fid in row["file_ids"]:
                # 交付时再核对分享有效性；链接从真实服务取得，模型永远看不到未付款链接。
                try:
                    share = self.delivery.create_share(UUID(fid))
                except DeliveryError as exc:
                    self.repo.query(
                        "UPDATE agent.checkouts SET last_error=%s WHERE id=%s",
                        (exc.code, row["id"]),
                    )
                    self.telemetry.emit(
                        "checkout.delivery_failed",
                        conversation_id=cid,
                        checkout_id=str(row["id"]),
                        code=exc.code,
                        level="ERROR",
                    )
                    raise
                if len(row["file_ids"]) > 1 and share.get("file_name"):
                    lines.append(share["file_name"])
                lines.append(share["share_url"])
                if share.get("extraction_code"):
                    lines.append("提取码：" + share["extraction_code"])
            text.append("\n".join(lines))
            ids.append(row["id"])
        return "\n\n".join(text), ids
