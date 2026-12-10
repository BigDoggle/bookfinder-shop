"""会话业务记录；短事务不跨模型或书库网络请求。"""

import hashlib
import json
from datetime import timedelta
from importlib.resources import files
from uuid import UUID, uuid4, uuid5

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from ..books.models import BookMetadata

BOOK_LOOKUP = "book_lookup"
GENERAL_TASK = "general_task"
WEB_TASK_KINDS = frozenset({BOOK_LOOKUP, GENERAL_TASK})
TASK_RESULT_REF = "result"

_LOOKUP_STEP_LIMIT = 32
# 与事项更新放在同一条 SQL 里，避免并行检索或旧 Worker 覆盖已经记录的步骤。
_APPEND_LOOKUP_STEP = (
    "jsonb_build_object('steps', CASE WHEN finder->'steps'->> -1 = %s "
    "THEN finder->'steps' ELSE "
    f"(CASE WHEN jsonb_array_length(finder->'steps') >= {_LOOKUP_STEP_LIMIT} "
    "THEN (finder->'steps') - 0 ELSE COALESCE(finder->'steps', '[]'::jsonb) END) "
    "|| jsonb_build_array(%s::text) END)"
)


def _lookup_steps(finder, action):
    steps = finder.get("steps", [])
    if steps and steps[-1] == action:
        return steps
    return [*steps[-(_LOOKUP_STEP_LIMIT - 1) :], action]


def has_task_result(item, reference):
    if reference != TASK_RESULT_REF:
        return any(entry["id"] == reference for entry in item["candidates"])
    task = item["finder"] or {}
    return (
        task.get("kind") in WEB_TASK_KINDS
        and task.get("status") in {"completed", "found", "not_found", "unavailable", "need_input"}
        and task.get("phase") == "reported"
    )


def selected_messages(message_seqs, message_seq, previous):
    # 卡片定位点与传给 Worker 的原文是两件事。未选原文时只传 Router 的委托。
    values = (
        message_seqs
        if message_seqs is not None
        else ([message_seq] if message_seq is not None else previous.get("message_seqs", []))
    )
    if len(values) > 8 or any(type(seq) is not int or seq < 1 for seq in values):
        raise ValueError("最多关联当前对话的八条用户消息")
    return list(dict.fromkeys(values))


def web_task_operation(
    kind, seen_seq, request_seq, instruction, images, message_seqs, book_link_only=False
):
    material = [instruction, images]
    if book_link_only:
        material.append("book_link_only")
    if message_seqs and message_seqs != [request_seq]:
        material.append(message_seqs)
    digest = hashlib.sha256(json.dumps(material).encode()).hexdigest()
    if kind == GENERAL_TASK:
        return f"general:{request_seq or seen_seq}:{digest}"
    return f"lookup:{seen_seq}:{digest}"


class AgentRepository:
    def __init__(self, pool, *, channel=None, visitor=None):
        self.pool = pool
        self.channel = channel
        self.visitor = visitor

    def for_visitor(self, visitor):
        return AgentRepository(self.pool, channel=self.channel, visitor=visitor)

    def add_media(self, cid, mid, kind, digest, width, height, size, binding, publish):
        # 单会话限额与写入串行化，避免并发绕过图片上限。
        with self.pool.connection() as conn:
            active = conn.execute(
                "SELECT id FROM agent.conversations WHERE id=%s AND deleted_at IS NULL FOR UPDATE",
                (cid,),
            ).fetchone()
            if not active:
                raise LookupError("会话不存在")
            count = conn.execute(
                "SELECT count(*) FROM agent.media WHERE conversation_id=%s", (cid,)
            ).fetchone()[0]
            existing = conn.execute("SELECT id FROM agent.media WHERE id=%s", (mid,)).fetchone()
            if count >= 100 and not existing:
                return None
            publish()
            conn.execute(
                "INSERT INTO agent.media(id,conversation_id,kind,sha256,width,height,"
                "size_bytes,binding) VALUES (%s,%s,%s,%s,%s,%s,%s,%s) "
                "ON CONFLICT(id) DO NOTHING",
                (mid, cid, kind, digest, width, height, size, Jsonb(binding)),
            )
        return self.query("SELECT * FROM agent.media WHERE id=%s", (mid,), one=True)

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
            "INSERT INTO agent.conversations(id,channel,account_id) VALUES (%s,%s,%s) RETURNING *",
            (uuid4(), self.channel or "console", self.visitor),
            one=True,
        )

    def conversation(self, cid):
        row = self.query(
            "SELECT * FROM agent.conversations WHERE id=%s AND deleted_at IS NULL "
            "AND channel=COALESCE(%s,channel) "
            "AND account_id IS NOT DISTINCT FROM COALESCE(%s,account_id)",
            (cid, self.channel, self.visitor),
            one=True,
        )
        if not row:
            raise LookupError("会话不存在")
        return row

    def conversations(self, deleted=False):
        return self.query(
            "SELECT * FROM agent.conversations WHERE (deleted_at IS NOT NULL)=%s "
            "AND channel=COALESCE(%s,channel) "
            "AND account_id IS NOT DISTINCT FROM COALESCE(%s,account_id) "
            "ORDER BY created_at DESC LIMIT 100",
            (deleted, self.channel, self.visitor),
        )

    def rename(self, cid, title):
        title = title.strip()
        if not title or len(title) > 80:
            raise ValueError("标题需为1～80个字符")
        row = self.query(
            "UPDATE agent.conversations SET title=%s,custom_title=true "
            "WHERE id=%s AND deleted_at IS NULL AND channel=COALESCE(%s,channel) "
            "AND account_id IS NOT DISTINCT FROM COALESCE(%s,account_id) RETURNING *",
            (title, cid, self.channel, self.visitor),
            one=True,
        )
        if not row:
            raise LookupError("会话不存在")
        return row

    def archive(self, cid):
        # 与 finish 的行锁串行化；即使模型仍在返回，也不能提交删除后的回复。
        row = self.query(
            "UPDATE agent.conversations "
            "SET deleted_at=COALESCE(deleted_at,clock_timestamp()),paused=true "
            "WHERE id=%s AND channel=COALESCE(%s,channel) "
            "AND account_id IS NOT DISTINCT FROM COALESCE(%s,account_id) RETURNING deleted_at",
            (cid, self.channel, self.visitor),
            one=True,
        )
        if not row:
            raise LookupError("会话不存在")
        return row["deleted_at"]

    def restore(self, cid, *, window: timedelta | None = None):
        # 恢复后保持暂停，由店主显式继续，避免旧任务突然向客户发消息。
        row = self.query(
            "UPDATE agent.conversations SET deleted_at=NULL,paused=true "
            "WHERE id=%s AND deleted_at IS NOT NULL "
            "AND (%s::interval IS NULL OR deleted_at > clock_timestamp() - %s::interval) "
            "AND channel=COALESCE(%s,channel) "
            "AND account_id IS NOT DISTINCT FROM COALESCE(%s,account_id) RETURNING *",
            (cid, window, window, self.channel, self.visitor),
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

    def uncommitted_inputs(self, cid, through):
        """检查点可先于发送事务保存，只用已提交的游标判断哪些输入仍待回复。"""
        return self.query(
            "SELECT i.seq,i.kind,i.external_id FROM agent.inbox i "
            "JOIN agent.conversations c ON c.id=i.conversation_id "
            "WHERE i.conversation_id=%s AND i.seq>c.processed_seq AND i.seq<=%s ORDER BY i.seq",
            (cid, through),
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

    @staticmethod
    def _lock_lookup_conversation(cur, cid, *, active=True):
        row = cur.execute(
            "SELECT paused,deleted_at FROM agent.conversations WHERE id=%s "
            "AND channel='web' AND account_id IS NOT NULL FOR UPDATE",
            (cid,),
        ).fetchone()
        return bool(row and not row["deleted_at"] and (not active or not row["paused"]))

    def change_lookup(
        self,
        cid,
        seen_seq,
        *,
        instruction=None,
        image_ids=None,
        iid=None,
        revision=None,
        title=None,
        message_seq=None,
        message_seqs=None,
        kind=None,
        book_link_only=None,
    ):
        """串行核对访客输入、任务归属并排队；未提交新说明时取消指定任务。"""
        with self.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            if not self._lock_lookup_conversation(cur, cid):
                raise LookupError("会话已暂停或不存在")
            if cur.execute(
                "SELECT 1 FROM agent.inbox WHERE conversation_id=%s AND kind='user' "
                "AND seq>%s LIMIT 1",
                (cid, seen_seq),
            ).fetchone():
                raise ValueError("NEW_INPUT_PENDING")
            item = None
            if iid:
                item = cur.execute(
                    "SELECT * FROM agent.items WHERE id=%s AND conversation_id=%s "
                    "AND finder->>'kind' IN ('book_lookup','general_task') "
                    "AND NOT cancelled FOR UPDATE",
                    (iid, cid),
                ).fetchone()
                if not item or item["revision"] != revision:
                    raise ValueError("LOOKUP_STALE")
            current_kind = item["finder"]["kind"] if item else None
            kind = current_kind or kind or GENERAL_TASK
            previous_scope = (item["finder"] if item else {}).get(
                "book_link_only", kind == BOOK_LOOKUP
            )
            if book_link_only is None:
                book_link_only = previous_scope
            if kind not in WEB_TASK_KINDS or (current_kind and kind != current_kind):
                raise ValueError("任务类型不能变更")
            selected = selected_messages(message_seqs, message_seq, item["finder"] if item else {})
            if selected and cur.execute(
                "SELECT count(*) AS n FROM agent.inbox WHERE conversation_id=%s AND kind='user' "
                "AND seq<=%s AND seq=ANY(%s)",
                (cid, seen_seq, selected),
            ).fetchone()["n"] != len(selected):
                raise ValueError("任务只能关联当前对话里已经收到的用户消息")
            message_seq = message_seq or (selected[-1] if message_seqs and selected else None)
            if message_seq is not None and message_seq > seen_seq:
                raise ValueError("任务只能关联当前对话里已经收到的用户消息")
            anchor = cur.execute(
                "SELECT seq FROM agent.inbox WHERE conversation_id=%s AND kind='user' "
                "AND seq<=%s AND (%s::bigint IS NULL OR seq=%s) ORDER BY seq DESC LIMIT 1",
                (cid, seen_seq, message_seq, message_seq),
            ).fetchone()
            if message_seq is not None and not anchor:
                raise ValueError("任务只能关联当前对话里已经收到的用户消息")
            request_seq = anchor["seq"] if anchor else None
            if instruction is None:
                if not item:
                    raise ValueError("取消必须指定当前任务")
                updates = {"steps": _lookup_steps(item["finder"], "cancelled")}
                if request_seq:
                    updates["request_seq"] = request_seq
                return cur.execute(
                    "UPDATE agent.items SET cancelled=true,waiting=false,revision=revision+1,"
                    "finder=finder || %s,updated_at=now() WHERE id=%s RETURNING *",
                    (Jsonb(updates), iid),
                ).fetchone()

            if image_ids is None:
                references = item["finder"]["image_ids"] if item else []
            else:
                references = list(dict.fromkeys(str(mid) for mid in image_ids))
            if len(references) > 4 or (
                references
                and cur.execute(
                    "SELECT count(DISTINCT m.id) AS n FROM agent.media m "
                    "JOIN agent.inbox i ON i.conversation_id=m.conversation_id "
                    "AND i.media_ids ? m.id::text WHERE m.conversation_id=%s "
                    "AND m.kind='upload' AND i.kind='user' AND i.seq<=%s AND m.id=ANY(%s)",
                    (cid, seen_seq, [UUID(mid) for mid in references]),
                ).fetchone()["n"]
                != len(references)
            ):
                raise ValueError("图片须出现在当前对话已接收的用户消息中")
            if (
                item
                and item["finder"].get("instruction") == instruction
                and item["finder"]["image_ids"] == references
                and item["finder"].get("message_seqs", []) == selected
                and book_link_only == previous_scope
                and item["finder"].get("request_seq") == request_seq
                and item["finder"].get("status") != "unavailable"
            ):
                return item
            task = {
                "kind": kind,
                "book_link_only": book_link_only,
                "phase": "pending",
                "image_ids": references,
                "instruction": instruction,
                "title": title or (item["finder"].get("title") if item else None),
                "request_seq": request_seq,
                "message_seqs": selected,
                "steps": _lookup_steps(
                    item["finder"] if item else {}, "updated" if item else "queued"
                ),
            }
            if item:
                return cur.execute(
                    "UPDATE agent.items SET expected='{}',finder=%s,candidates='[]',"
                    "waiting=true,revision=revision+1,updated_at=now() WHERE id=%s RETURNING *",
                    (Jsonb(task), iid),
                ).fetchone()
            if kind == BOOK_LOOKUP:
                existing = cur.execute(
                    "SELECT * FROM agent.items WHERE conversation_id=%s AND NOT cancelled "
                    "AND finder->>'kind'='book_lookup' AND finder->>'instruction'=%s "
                    "AND finder->'image_ids'=%s ORDER BY updated_at DESC LIMIT 1",
                    (cid, instruction, Jsonb(references)),
                ).fetchone()
                if existing:
                    return existing
            operation = web_task_operation(
                kind, seen_seq, request_seq, instruction, references, selected, book_link_only
            )
            return cur.execute(
                "INSERT INTO agent.items(id,conversation_id,operation_id,expected,finder) "
                "VALUES (%s,%s,%s,'{}',%s) ON CONFLICT(conversation_id,operation_id) "
                "DO UPDATE SET operation_id=excluded.operation_id RETURNING *",
                (uuid5(UUID(str(cid)), operation), cid, operation, Jsonb(task)),
            ).fetchone()

    def due_lookups(self):
        return self.query(
            "SELECT i.id,i.conversation_id FROM agent.items i "
            "JOIN agent.conversations c ON c.id=i.conversation_id "
            "WHERE c.channel='web' AND c.account_id IS NOT NULL AND NOT c.paused "
            "AND c.deleted_at IS NULL AND NOT i.cancelled "
            "AND i.finder->>'kind' IN ('book_lookup','general_task') "
            "AND i.finder->>'phase' IN ('pending','running') ORDER BY i.updated_at LIMIT 50"
        )

    def lookup_cards(self, cid):
        return self.query(
            "SELECT id,revision,cancelled,finder->>'phase' AS phase,finder->>'status' AS result, "
            "finder->>'activity' AS activity,finder->'request_seq' AS request_seq, "
            "finder->'steps' AS steps, "
            "COALESCE(finder->>'title',candidates->0->'candidate'->'metadata'->>'title', "
            "expected->>'title',CASE WHEN finder->>'kind'='general_task' THEN '任务' END) AS title "
            "FROM agent.items WHERE conversation_id=%s "
            "AND finder->>'kind' IN ('book_lookup','general_task') ORDER BY updated_at DESC,id",
            (cid,),
        )

    def claim_lookup(self, cid, iid, claim):
        # 调用者持有任务级 advisory lock。running 可在原连接退出后接手。
        with self.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            if not self._lock_lookup_conversation(cur, cid):
                return None
            return cur.execute(
                f"UPDATE agent.items SET finder=finder || %s || {_APPEND_LOOKUP_STEP} "
                "WHERE id=%s AND conversation_id=%s AND NOT cancelled "
                "AND finder->>'kind' IN ('book_lookup','general_task') "
                "AND finder->>'phase' IN ('pending','running') "
                "RETURNING *",
                (
                    Jsonb({"phase": "running", "claim": claim, "activity": "preparing"}),
                    "preparing",
                    "preparing",
                    iid,
                    cid,
                ),
            ).fetchone()

    def set_lookup_activity(self, cid, iid, revision, claim, activity):
        # 同一任务可被修订或重领，旧执行的进度也必须通过版本和领取凭据校验。
        return (
            self.query(
                f"UPDATE agent.items SET finder=finder || %s || {_APPEND_LOOKUP_STEP} "
                "WHERE conversation_id=%s AND id=%s "
                "AND revision=%s AND NOT cancelled "
                "AND finder->>'kind' IN ('book_lookup','general_task') "
                "AND finder->>'phase'='running' AND finder->>'claim'=%s RETURNING id",
                (Jsonb({"activity": activity}), activity, activity, cid, iid, revision, claim),
                one=True,
            )
            is not None
        )

    def report_lookup(self, cid, iid, revision, claim, report, candidates):
        """保存已核验结果并可靠唤醒 Router，旧执行不能污染新版本。"""
        with self.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            if not self._lock_lookup_conversation(cur, cid, active=False):
                return None
            item = cur.execute(
                f"UPDATE agent.items SET finder=finder || %s || {_APPEND_LOOKUP_STEP},"
                "candidates=%s,waiting=false,updated_at=now() WHERE id=%s AND conversation_id=%s "
                "AND revision=%s AND NOT cancelled "
                "AND finder->>'kind' IN ('book_lookup','general_task') "
                "AND finder->>'phase'='running' AND finder->>'claim'=%s "
                "RETURNING finder->>'kind' AS kind",
                (
                    Jsonb({"phase": "reported", **report}),
                    report["status"],
                    report["status"],
                    Jsonb(candidates),
                    iid,
                    cid,
                    revision,
                    claim,
                ),
            ).fetchone()
            if not item:
                return None
            event = {"item_id": str(iid), "revision": revision, "kind": item["kind"], **report}
            return cur.execute(
                "INSERT INTO agent.inbox(conversation_id,external_id,kind,content) "
                "VALUES (%s,%s,'result',%s) ON CONFLICT DO NOTHING RETURNING seq",
                (cid, f"lookup:{iid}:{revision}", json.dumps(event, ensure_ascii=False)),
            ).fetchone()

    def lookup_event_current(self, cid, external_id):
        try:
            _, iid, revision = external_id.split(":")
            item = self.item(cid, UUID(iid))
            return not item["cancelled"] and item["revision"] == int(revision)
        except (LookupError, ValueError):
            return False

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
                if (
                    changed
                    and cur.execute(
                        "SELECT 1 FROM agent.checkouts WHERE item_id=%s AND paid_at IS NOT NULL",
                        (iid,),
                    ).fetchone()
                ):
                    raise ValueError("PAID_PURCHASE_USE_SUPPORT")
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
            if cur.execute(
                "SELECT 1 FROM agent.checkouts WHERE item_id=%s AND paid_at IS NOT NULL",
                (iid,),
            ).fetchone() and not any(
                all(
                    old.get(k) == selection.get(k)
                    for k in ("candidate_id", "job_id", "file_id", "expected")
                )
                for old in row["selections"]
            ):
                raise ValueError("PAID_PURCHASE_USE_SUPPORT")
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
            "IN ('pending','resume','running','checking') AND c.channel=COALESCE(%s,c.channel) "
            "ORDER BY i.updated_at LIMIT 50",
            (self.channel,),
        )

    def cancel(self, cid, iid, revision):
        with self.pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            item = cur.execute(
                "SELECT id FROM agent.items WHERE id=%s AND conversation_id=%s AND revision=%s "
                "FOR UPDATE",
                (iid, cid, revision),
            ).fetchone()
            if not item:
                raise ValueError("ITEM_STALE")
            if cur.execute(
                "SELECT 1 FROM agent.checkouts WHERE item_id=%s AND paid_at IS NOT NULL",
                (iid,),
            ).fetchone():
                raise ValueError("PAID_PURCHASE_USE_SUPPORT")
            return cur.execute(
                "UPDATE agent.items SET cancelled=true,waiting=false,revision=revision+1,"
                "confirmed=NULL,updated_at=now() WHERE id=%s RETURNING id",
                (iid,),
            ).fetchone()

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
            if row["channel"] == "web":
                for ref in candidates:
                    iid, revision, candidate = ref.split(":")
                    item = cur.execute(
                        "SELECT candidates,finder FROM agent.items WHERE id=%s "
                        "AND conversation_id=%s AND revision=%s AND NOT cancelled FOR UPDATE",
                        (iid, cid, int(revision)),
                    ).fetchone()
                    if not item or not has_task_result(item, candidate):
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
                    or (
                        row["channel"] != "console"
                        and not checkout["delivered_at"]
                        and not checkout["delivery_requested_seq"]
                    )
                    or (row["channel"], checkout["payment_kind"])
                    not in {("console", "simulated"), ("xianyu", "xianyu")}
                    or (
                        checkout["delivered_at"]
                        and checkout["resend_seq"] <= checkout["last_resend_seq"]
                    )
                ):
                    return False
                if row["channel"] == "xianyu":
                    from ..channels.commerce import commerce_for

                    if not commerce_for(self, row["channel"]).verified(checkout_id):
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
                    "(id,conversation_id,input_seq,content,candidates,images,state,checkout_ids) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING id",
                    (
                        uuid5(UUID(str(cid)), f"reply:{seq}"),
                        cid,
                        seq,
                        content,
                        Jsonb(candidates),
                        Jsonb(list(images)),
                        "sent" if row["channel"] in {"web", "console"} else "pending",
                        list(checkout_ids),
                    ),
                ).fetchone()
                if checkout_ids and not inserted:
                    return False
                for checkout_id in checkout_ids if row["channel"] == "console" else ():
                    cur.execute(
                        "UPDATE agent.checkouts SET "
                        "delivered_at=COALESCE(delivered_at,now()),last_error=NULL, "
                        "last_resend_seq=GREATEST(last_resend_seq,LEAST(resend_seq,%s)) "
                        "WHERE id=%s",
                        (seq, checkout_id),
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
            "AND c.channel=COALESCE(%s,c.channel) "
            "AND (c.channel<>'web' OR c.account_id IS NOT NULL) "
            "AND (retry_at IS NULL OR retry_at<=now()) AND EXISTS "
            "(SELECT 1 FROM agent.inbox i WHERE i.conversation_id=c.id "
            "AND i.seq>c.processed_seq) ORDER BY created_at LIMIT 100",
            (self.channel,),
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
