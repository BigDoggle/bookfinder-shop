"""会话业务记录；短事务不跨模型或书库网络请求。"""

from importlib.resources import files
from uuid import UUID, uuid4, uuid5

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from ..books.models import BookMetadata


class AgentRepository:
    def __init__(self, pool):
        self.pool = pool

    def query(self, sql, params=(), *, one=False):
        with self.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(sql, params)
            return cur.fetchone() if one else cur.fetchall() if cur.description else []

    def initialize(self):
        with self.pool.connection() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(836157202)")
            conn.execute(
                files(__package__).joinpath("schema.sql").read_text("utf-8"), prepare=False
            )

    def create(self):
        return self.query(
            "INSERT INTO agent.conversations(id) VALUES (%s) RETURNING *", (uuid4(),), one=True
        )

    def conversation(self, cid):
        row = self.query(
            "SELECT * FROM agent.conversations WHERE id=%s AND deleted_at IS NULL", (cid,), one=True
        )
        if not row:
            raise LookupError("会话不存在")
        return row

    def conversations(self, deleted=False):
        return self.query(
            "SELECT * FROM agent.conversations WHERE (deleted_at IS NOT NULL)=%s "
            "ORDER BY created_at DESC LIMIT 100",
            (deleted,),
        )

    def rename(self, cid, title):
        title = title.strip()
        if not title or len(title) > 80:
            raise ValueError("标题需为1～80个字符")
        row = self.query(
            "UPDATE agent.conversations SET title=%s,custom_title=true "
            "WHERE id=%s AND deleted_at IS NULL RETURNING *",
            (title, cid),
            one=True,
        )
        if not row:
            raise LookupError("会话不存在")
        return row

    def archive(self, cid):
        # 与 finish 的行锁串行化；即使模型仍在返回，也不能提交删除后的回复。
        row = self.query(
            "UPDATE agent.conversations SET deleted_at=COALESCE(deleted_at,now()),paused=true "
            "WHERE id=%s RETURNING id",
            (cid,),
            one=True,
        )
        if not row:
            raise LookupError("会话不存在")

    def restore(self, cid):
        # 恢复后保持暂停，由店主显式继续，避免旧任务突然向客户发消息。
        row = self.query(
            "UPDATE agent.conversations SET deleted_at=NULL,paused=true "
            "WHERE id=%s AND deleted_at IS NOT NULL RETURNING *",
            (cid,),
            one=True,
        )
        if not row:
            raise LookupError("已删除会话不存在")
        return row

    def receive(self, cid, external_id, content, kind="user", media_ids=()):
        with self.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            # 与最终回复提交使用同一行锁，定义消息到达与发送提交的先后顺序。
            if not cur.execute(
                "SELECT id FROM agent.conversations WHERE id=%s AND deleted_at IS NULL FOR UPDATE",
                (cid,),
            ).fetchone():
                raise LookupError("会话不存在")
            media_ids = list(dict.fromkeys(str(UUID(str(x))) for x in media_ids))
            if media_ids and (
                kind != "user"
                or len(media_ids) > 4
                or cur.execute(
                    "SELECT count(*) AS n FROM agent.media WHERE conversation_id=%s AND id=ANY(%s)",
                    (cid, [UUID(x) for x in media_ids]),
                ).fetchone()["n"]
                != len(media_ids)
            ):
                raise ValueError("图片不属于当前会话")
            row = cur.execute(
                "INSERT INTO agent.inbox(conversation_id,external_id,kind,content,media_ids) "
                "VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING *",
                (cid, external_id, kind, content, Jsonb(media_ids)),
            ).fetchone()
            if row and kind == "user":
                cur.execute(
                    "UPDATE agent.conversations SET failure_count=0,retry_at=NULL,"
                    "last_error=NULL,title=CASE WHEN title='新会话' AND "
                    "NOT custom_title THEN %s ELSE title END "
                    "WHERE id=%s",
                    (content[:28] or "图片找书", cid),
                )
            return row

    def pending(self, cid, after):
        return self.query(
            "SELECT * FROM agent.inbox WHERE conversation_id=%s AND seq>%s ORDER BY seq LIMIT 100",
            (cid, after),
        )

    def history(self, cid):
        # 页面加载近期窗口，不把整个长期会话一次性搬入浏览器。
        return list(
            reversed(
                self.query(
                    "SELECT * FROM agent.inbox WHERE conversation_id=%s AND kind='user' "
                    "ORDER BY seq DESC LIMIT 200",
                    (cid,),
                )
            )
        )

    def latest(self, cid):
        return self.query(
            "SELECT COALESCE(MAX(seq),0) AS seq FROM agent.inbox WHERE conversation_id=%s",
            (cid,),
            one=True,
        )["seq"]

    def message(self, cid, seq):
        return self.query(
            "SELECT * FROM agent.inbox WHERE conversation_id=%s AND seq=%s", (cid, seq), one=True
        )

    def items(self, cid):
        return self.query(
            "SELECT * FROM agent.items WHERE conversation_id=%s ORDER BY updated_at", (cid,)
        )

    def item(self, cid, iid):
        row = self.query(
            "SELECT * FROM agent.items WHERE id=%s AND conversation_id=%s", (iid, cid), one=True
        )
        if not row:
            raise LookupError("事项不属于当前会话")
        return row

    def save_search(self, cid, op, expected, candidates, iid=None, revision=None):
        with self.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            if iid:
                row = cur.execute(
                    "SELECT * FROM agent.items WHERE id=%s AND conversation_id=%s FOR UPDATE",
                    (iid, cid),
                ).fetchone()
                if not row or row["revision"] != revision:
                    raise ValueError("事项版本已变化，重新读取当前事项")
                changed = BookMetadata.model_validate(
                    row["expected"]
                ) != BookMetadata.model_validate(expected)
                new_revision = revision + int(changed)
                result = cur.execute(
                    "UPDATE agent.items SET expected=%s,revision=%s,candidates=%s,"
                    "confirmed=CASE WHEN %s THEN NULL ELSE confirmed END,"
                    "selections=CASE WHEN %s THEN '[]'::jsonb ELSE selections END,"
                    "cancelled=false,waiting=true,updated_at=now() WHERE id=%s RETURNING *",
                    (Jsonb(expected), new_revision, Jsonb(candidates), changed, changed, iid),
                ).fetchone()
            else:
                result = cur.execute(
                    "INSERT INTO agent.items(id,conversation_id,operation_id,expected,candidates) "
                    "VALUES (%s,%s,%s,%s,%s) ON CONFLICT(conversation_id,operation_id) "
                    "DO UPDATE SET operation_id=excluded.operation_id RETURNING *",
                    (uuid5(UUID(str(cid)), op), cid, op, Jsonb(expected), Jsonb(candidates)),
                ).fetchone()
            return result

    def select(self, cid, iid, revision, selection, confirmation=None):
        with self.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            row = cur.execute(
                "SELECT * FROM agent.items WHERE id=%s AND conversation_id=%s "
                "AND revision=%s AND NOT cancelled FOR UPDATE",
                (iid, cid, revision),
            ).fetchone()
            if not row:
                raise ValueError("事项已修改或取消")
            selections = [
                s
                for s in row["selections"]
                if s["candidate_id"] != selection["candidate_id"]
                and not (s.get("expected") and s.get("expected") == selection.get("expected"))
            ]
            selections.append(selection)
            confirmed = row["confirmed"]
            if confirmation:
                confirmed = confirmed or {"revision": revision, "candidates": {}}
                confirmed["candidates"][selection["candidate_id"]] = confirmation["message_seq"]
            cur.execute(
                "UPDATE agent.items SET selections=%s,confirmed=%s,"
                "waiting=true,updated_at=now() WHERE id=%s",
                (Jsonb(selections), Jsonb(confirmed) if confirmed else None, iid),
            )

    def queue_finder(self, cid, iid, revision):
        """同一版本已在找书时不另开任务。要求变化后的新版本会提高代次并重新排队。"""
        with self.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            row = cur.execute(
                "SELECT * FROM agent.items WHERE id=%s AND conversation_id=%s FOR UPDATE",
                (iid, cid),
            ).fetchone()
            if not row or row["revision"] != revision or row["cancelled"]:
                raise ValueError("事项已修改或取消")
            current = row["finder"] or {}
            active = {"pending", "running", "resume", "checking", "waiting_file"}
            if current.get("revision") == revision and current.get("phase") in active:
                return row
            finder = {
                "thread_id": f"finder:{iid}",
                "revision": revision,
                "phase": "pending",
                "epoch": int(current.get("epoch") or 0) + 1,
            }
            return cur.execute(
                "UPDATE agent.items SET finder=%s,waiting=true,updated_at=now() "
                "WHERE id=%s RETURNING *",
                (Jsonb(finder), iid),
            ).fetchone()

    def claim_finder(self, iid, epoch, phases, new_phase):
        return self.query(
            "UPDATE agent.items SET finder=jsonb_set(finder,'{phase}',to_jsonb(%s::text)),"
            "updated_at=now() WHERE id=%s AND COALESCE((finder->>'epoch')::int,0)=%s "
            "AND finder->>'phase'=ANY(%s) RETURNING *",
            (new_phase, iid, epoch, list(phases)),
            one=True,
        )

    def resume_finder(self, iid, revision):
        with self.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            row = cur.execute(
                "SELECT * FROM agent.items WHERE id=%s AND revision=%s AND NOT cancelled "
                "FOR UPDATE",
                (iid, revision),
            ).fetchone()
            finder = (row or {}).get("finder") or {}
            if finder.get("phase") != "waiting_file" or finder.get("revision") != revision:
                return None
            finder = {
                **finder,
                "phase": "resume",
                "epoch": int(finder.get("epoch") or 0) + 1,
            }
            return cur.execute(
                "UPDATE agent.items SET finder=%s,updated_at=now() WHERE id=%s RETURNING *",
                (Jsonb(finder), iid),
            ).fetchone()

    def complete_finder(self, iid, epoch, phase, waiting):
        return self.query(
            "UPDATE agent.items SET finder=jsonb_set(finder,'{phase}',to_jsonb(%s::text)),"
            "waiting=%s,updated_at=now() WHERE id=%s AND NOT cancelled "
            "AND COALESCE((finder->>'epoch')::int,0)=%s "
            "AND finder->>'phase'=ANY(%s) RETURNING *",
            (phase, waiting, iid, epoch, ["running", "checking"]),
            one=True,
        )

    def due_finders(self):
        return self.query(
            "SELECT i.* FROM agent.items i JOIN agent.conversations c "
            "ON c.id=i.conversation_id WHERE c.deleted_at IS NULL AND NOT c.paused "
            "AND NOT i.cancelled AND i.finder->>'phase' "
            "IN ('pending','resume','running','checking') ORDER BY i.updated_at LIMIT 50"
        )

    def cancel(self, cid, iid, revision):
        return self.query(
            "UPDATE agent.items SET cancelled=true,waiting=false,revision=revision+1,"
            "confirmed=NULL,"
            "updated_at=now() WHERE id=%s AND conversation_id=%s AND revision=%s "
            "RETURNING id",
            (iid, cid, revision),
            one=True,
        )

    def finish(self, cid, seq, content, candidates, images=(), checkout_ids=()):
        with self.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            row = cur.execute(
                "SELECT * FROM agent.conversations WHERE id=%s FOR UPDATE", (cid,)
            ).fetchone()
            latest = cur.execute(
                "SELECT COALESCE(MAX(seq),0) AS seq FROM agent.inbox WHERE conversation_id=%s",
                (cid,),
            ).fetchone()["seq"]
            if not row or row["paused"] or row["deleted_at"] or latest > seq:
                return False
            for checkout_id in checkout_ids:
                checkout = cur.execute(
                    "SELECT * FROM agent.checkouts WHERE id=%s AND conversation_id=%s FOR UPDATE",
                    (checkout_id, cid),
                ).fetchone()
                if (
                    not checkout
                    or not checkout["paid_at"]
                    or not checkout["ready_at"]
                    or checkout["payment_kind"] != "simulated"
                    or checkout["delivered_at"]
                ):
                    return False
                item = cur.execute(
                    "SELECT * FROM agent.items WHERE id=%s FOR UPDATE", (checkout["item_id"],)
                ).fetchone()
                from .shopping import selection_key

                if (
                    item["cancelled"]
                    or item["revision"] != checkout["revision"]
                    or selection_key(item) != checkout["selection_key"]
                ):
                    return False
                valid_files = cur.execute(
                    "SELECT count(*) AS n FROM bookfinder.file_assets WHERE id=ANY(%s) "
                    "AND review_status='ACCEPTED' AND storage_status='AVAILABLE'",
                    ([UUID(fid) for fid in checkout["file_ids"]],),
                ).fetchone()["n"]
                if valid_files != len(checkout["file_ids"]):
                    return False
            if content:
                inserted = cur.execute(
                    "INSERT INTO agent.outbox"
                    "(id,conversation_id,input_seq,content,candidates,images,state) "
                    "VALUES (%s,%s,%s,%s,%s,%s,'sent') ON CONFLICT DO NOTHING RETURNING id",
                    (
                        uuid5(UUID(str(cid)), f"reply:{seq}"),
                        cid,
                        seq,
                        content,
                        Jsonb(candidates),
                        Jsonb(list(images)),
                    ),
                ).fetchone()
                if checkout_ids and not inserted:
                    return False
                for checkout_id in checkout_ids:
                    cur.execute(
                        "UPDATE agent.checkouts SET delivered_at=now(),last_error=NULL WHERE id=%s",
                        (checkout_id,),
                    )
            cur.execute(
                "UPDATE agent.conversations SET processed_seq=%s,failure_count=0,"
                "retry_at=NULL,last_error=NULL WHERE id=%s",
                (seq, cid),
            )
            return True

    def fail(self, cid, code):
        self.query(
            "UPDATE agent.conversations SET failure_count=failure_count+1,last_error=%s,"
            "retry_at=now()+interval '15 seconds' WHERE id=%s",
            (code, cid),
        )

    def pause(self, cid, paused):
        self.conversation(cid)
        self.query(
            "UPDATE agent.conversations SET paused=%s,failure_count=0,retry_at=NULL "
            "WHERE id=%s AND deleted_at IS NULL",
            (paused, cid),
        )

    def runnable(self):
        return self.query(
            "SELECT c.id FROM agent.conversations c WHERE NOT paused "
            "AND deleted_at IS NULL AND failure_count<3 "
            "AND (retry_at IS NULL OR retry_at<=now()) AND EXISTS "
            "(SELECT 1 FROM agent.inbox i WHERE i.conversation_id=c.id "
            "AND i.seq>c.processed_seq) ORDER BY created_at LIMIT 100"
        )

    def replies(self, cid):
        return list(
            reversed(
                self.query(
                    "SELECT * FROM agent.outbox WHERE conversation_id=%s AND state='sent' "
                    "ORDER BY input_seq DESC LIMIT 200",
                    (cid,),
                )
            )
        )

    def displayed(self, cid, reference, before_seq):
        return self.query(
            "SELECT id FROM agent.outbox WHERE conversation_id=%s AND state='sent' "
            "AND candidates @> %s AND input_seq<%s LIMIT 1",
            (cid, Jsonb([reference]), before_seq),
            one=True,
        )

    def latest_display(self, cid, before_seq):
        """只使用最近一次真实候选展示，普通问候不会抹掉它，也不计入历史未展示候选。"""
        return self.query(
            "SELECT * FROM agent.outbox WHERE conversation_id=%s AND state='sent' "
            "AND candidates<>'[]'::jsonb AND input_seq<%s ORDER BY input_seq DESC LIMIT 1",
            (cid, before_seq),
            one=True,
        )

    def try_lock(self, cid):
        # 会话级 advisory lock 随连接释放，进程退出后可被接手；不依赖进程内锁。
        conn = self.pool.getconn()
        try:
            acquired = conn.execute(
                "SELECT pg_try_advisory_lock(hashtextextended(%s,42))", (str(cid),)
            ).fetchone()[0]
            conn.commit()
            if acquired:
                return conn
        except BaseException:
            self.pool.putconn(conn)
            raise
        self.pool.putconn(conn)
        return None

    def unlock(self, conn, cid):
        try:
            conn.execute("SELECT pg_advisory_unlock(hashtextextended(%s,42))", (str(cid),))
            conn.commit()
        finally:
            self.pool.putconn(conn)
