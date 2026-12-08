"""渠道持久化沿用 Agent 表；每条回复的图文部分分别保存发送结果。"""

from uuid import uuid4

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .protocol import ChannelError


class ChannelRepository:
    def __init__(self, repo):
        self.repo = repo

    def defer(self, account, message, code):
        self.repo.query(
            "INSERT INTO agent.xianyu_pending_inputs"
            "(account_id,chat_id,peer_id,first_ms,last_error) "
            "VALUES (%s,%s,%s,%s,%s) ON CONFLICT(account_id,chat_id) DO UPDATE SET "
            "first_ms=LEAST(xianyu_pending_inputs.first_ms,EXCLUDED.first_ms),"
            "retry_at=now()+interval '5 seconds',last_error=EXCLUDED.last_error",
            (account, message.chat, message.peer, message.created_ms, code),
        )

    def pending_inputs(self, account):
        return self.repo.query(
            "SELECT * FROM agent.xianyu_pending_inputs WHERE account_id=%s "
            "AND attempts<5 AND retry_at<=now() ORDER BY retry_at LIMIT 20",
            (account,),
        )

    def finish_input(self, account, chat, code=None):
        if code:
            self.repo.query(
                "UPDATE agent.xianyu_pending_inputs SET attempts=attempts+1,"
                "retry_at=now()+interval '30 seconds',last_error=%s "
                "WHERE account_id=%s AND chat_id=%s",
                (code, account, chat),
            )
        else:
            self.repo.query(
                "DELETE FROM agent.xianyu_pending_inputs WHERE account_id=%s AND chat_id=%s",
                (account, chat),
            )

    def prepare_admission(self, account, allowed, since_ms):
        """首次部署设接管起点；升级前无准入证明的会话保留记录但隔离。"""
        with self.repo.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            row = cur.execute(
                "INSERT INTO agent.xianyu_admission_accounts VALUES (%s,%s) "
                "ON CONFLICT(account_id) DO UPDATE SET account_id=EXCLUDED.account_id "
                "RETURNING accept_since_ms",
                (account, since_ms),
            ).fetchone()
            cur.execute(
                "UPDATE agent.xianyu_pending_inputs SET attempts=0,retry_at=now() "
                "WHERE account_id=%s AND last_error IN "
                "('LOGIN_REQUIRED','LOGIN_EXPIRED','ACCOUNT_VERIFICATION_REQUIRED')",
                (account,),
            )
            cur.execute(
                "UPDATE agent.conversations SET paused=true WHERE channel='xianyu' "
                "AND account_id=%s AND (channel_scope='{}'::jsonb OR "
                "NOT (channel_scope->>'listing_id'=ANY(%s)))",
                (account, list(allowed)),
            )
            cur.execute(
                "UPDATE agent.outbox o SET state='superseded' FROM agent.conversations c "
                "WHERE c.id=o.conversation_id AND c.channel='xianyu' AND c.account_id=%s "
                "AND c.paused AND o.state='pending'",
                (account,),
            )
            return row["accept_since_ms"]

    def admit(self, scope, created_ms, since_ms):
        if created_ms < since_ms:
            raise ChannelError("ADMISSION_BEFORE_TAKEOVER")
        with self.repo.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            row = cur.execute(
                "INSERT INTO agent.conversations(id,channel,account_id,external_chat_id,"
                "external_peer_id,channel_scope) VALUES (%s,'xianyu',%s,%s,%s,%s) "
                "ON CONFLICT(channel,account_id,external_chat_id) DO UPDATE "
                "SET external_chat_id=EXCLUDED.external_chat_id RETURNING *",
                (
                    uuid4(),
                    scope.account,
                    scope.chat,
                    scope.peer,
                    Jsonb({"listing_id": scope.listing, "since_ms": created_ms}),
                ),
            ).fetchone()
            if row["external_peer_id"] != scope.peer:
                raise ChannelError("ADMISSION_PEER_MISMATCH")
            binding = row["channel_scope"]
            if not binding:
                raise ChannelError("ADMISSION_LEGACY_REVIEW_REQUIRED")
            if binding.get("listing_id") != scope.listing:
                # 同一平台聊天换商品时，不把原商品的上下文带进新商品。
                cur.execute("UPDATE agent.conversations SET paused=true WHERE id=%s", (row["id"],))
                return None
            if row["deleted_at"] or row["paused"] or created_ms < binding["since_ms"]:
                return None
            return row["id"]

    def scope_matches(self, scope):
        return bool(
            self.repo.query(
                "SELECT 1 FROM agent.conversations WHERE channel='xianyu' AND account_id=%s "
                "AND external_chat_id=%s AND external_peer_id=%s AND NOT paused "
                "AND deleted_at IS NULL AND channel_scope->>'listing_id'=%s",
                (scope.account, scope.chat, scope.peer, scope.listing),
                one=True,
            )
        )

    def suspend(self, account, chat):
        self.repo.query(
            "UPDATE agent.conversations SET paused=true WHERE channel='xianyu' "
            "AND account_id=%s AND external_chat_id=%s",
            (account, chat),
        )

    def route(self, account, chat, peer):
        with self.repo.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            row = cur.execute(
                "INSERT INTO agent.conversations(id,channel,account_id,external_chat_id,"
                "external_peer_id) VALUES (%s,'xianyu',%s,%s,%s) "
                "ON CONFLICT(channel,account_id,external_chat_id) DO UPDATE "
                "SET external_chat_id=EXCLUDED.external_chat_id RETURNING *",
                (uuid4(), account, chat, peer),
            ).fetchone()
            if row["external_peer_id"] != peer:
                raise ChannelError("CHAT_IDENTITY_CONFLICT")
            if row["deleted_at"]:
                return None
            return row["id"]

    def recover(self, account):
        # 进程中断时正在发出的消息可能已到平台，不能直接当成未发送重试。
        self.repo.query(
            "UPDATE agent.outbox o SET state='unknown' FROM agent.conversations c "
            "WHERE c.id=o.conversation_id AND c.channel='xianyu' AND c.account_id=%s "
            "AND o.state='sending'",
            (account,),
        )

    def claim(self, account):
        with self.repo.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            row = cur.execute(
                "SELECT o.*,c.external_chat_id,c.external_peer_id FROM agent.outbox o "
                "JOIN agent.conversations c ON c.id=o.conversation_id "
                "WHERE c.channel='xianyu' AND c.account_id=%s AND NOT c.paused "
                "AND c.deleted_at IS NULL AND o.state='pending' "
                "AND (o.retry_at IS NULL OR o.retry_at<=now()) "
                "AND NOT EXISTS(SELECT 1 FROM agent.outbox earlier "
                "WHERE earlier.conversation_id=o.conversation_id AND earlier.input_seq<o.input_seq "
                "AND earlier.state NOT IN ('sent','superseded')) "
                "ORDER BY o.created_at LIMIT 1 FOR UPDATE OF o SKIP LOCKED",
                (account,),
            ).fetchone()
            if not row:
                return None
            if not self.valid(cur, row):
                cur.execute("UPDATE agent.outbox SET state='superseded' WHERE id=%s", (row["id"],))
                return None
            cur.execute(
                "UPDATE agent.outbox SET state='sending',send_attempts=send_attempts+1 WHERE id=%s",
                (row["id"],),
            )
            return row

    def retry_output(self, oid, parts):
        self.repo.query(
            "UPDATE agent.outbox SET state='pending',delivery=%s,"
            "retry_at=now()+interval '15 seconds' WHERE id=%s",
            (Jsonb(parts), oid),
        )

    @staticmethod
    def valid(cur, row):
        state = cur.execute(
            "SELECT paused,deleted_at FROM agent.conversations WHERE id=%s FOR UPDATE",
            (row["conversation_id"],),
        ).fetchone()
        latest = cur.execute(
            "SELECT COALESCE(max(seq),0) AS n FROM agent.inbox WHERE conversation_id=%s",
            (row["conversation_id"],),
        ).fetchone()["n"]
        return not state["paused"] and not state["deleted_at"] and latest <= row["input_seq"]

    def before_part(self, row):
        with self.repo.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            if not self.valid(cur, row):
                cur.execute("UPDATE agent.outbox SET state='superseded' WHERE id=%s", (row["id"],))
                return False
            return True

    def record(self, oid, parts, state):
        with self.repo.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            row = cur.execute(
                "UPDATE agent.outbox SET delivery=%s,state=%s WHERE id=%s "
                "RETURNING checkout_ids,input_seq",
                (Jsonb(parts), state, oid),
            ).fetchone()
            if state == "sent" and row and row["checkout_ids"]:
                # 真实交付以平台接受全部内容为准，不在本地排队时提前记为交付。
                cur.execute(
                    "UPDATE agent.checkouts SET "
                    "delivered_at=COALESCE(delivered_at,now()),last_error=NULL, "
                    "last_resend_seq=GREATEST(last_resend_seq,LEAST(resend_seq,%s)) "
                    "WHERE id=ANY(%s)",
                    (row["input_seq"], row["checkout_ids"]),
                )

    def problems(self, account):
        return self.repo.query(
            "SELECT o.id,o.conversation_id,o.input_seq,o.state,o.delivery FROM agent.outbox o "
            "JOIN agent.conversations c ON c.id=o.conversation_id WHERE c.channel='xianyu' "
            "AND c.account_id=%s AND o.state IN ('unknown','failed') "
            "ORDER BY o.created_at LIMIT 50",
            (account,),
        )

    def counts(self, account):
        return self.repo.query(
            "SELECT o.state,count(*) AS count FROM agent.outbox o "
            "JOIN agent.conversations c ON c.id=o.conversation_id "
            "WHERE c.channel='xianyu' AND c.account_id=%s GROUP BY o.state",
            (account,),
        )

    def resolve(self, account, oid, action):
        if action not in {"retry", "supersede"}:
            raise ValueError("仅支持核对后重试或作废")
        rows = self.repo.query(
            "UPDATE agent.outbox o SET state=%s FROM agent.conversations c "
            "WHERE c.id=o.conversation_id AND c.channel='xianyu' AND c.account_id=%s "
            "AND o.id=%s AND o.state IN ('unknown','failed') RETURNING o.id",
            ("pending" if action == "retry" else "superseded", account, oid),
        )
        if not rows:
            raise LookupError("消息不存在或不能操作")
