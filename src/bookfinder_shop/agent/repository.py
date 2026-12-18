"""会话业务记录；短事务不跨模型或书库网络请求。"""

import hashlib
import json
from datetime import timedelta
from importlib.resources import files
from uuid import UUID, uuid4, uuid5

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

BOOK_LOOKUP = "book_lookup"
GENERAL_TASK = "general_task"
WEB_TASK_KINDS = frozenset({BOOK_LOOKUP, GENERAL_TASK})
TASK_RESULT_REF = "result"

_LOOKUP_STEP_LIMIT = 32
# 与事项更新放在同一条 SQL 里，避免并行检索或旧 Worker 覆盖已经记录的步骤。
_APPEND_LOOKUP_STEP = (
    "jsonb_build_object('steps', CASE WHEN finder->'steps'-> -1 = %s::jsonb "
    "THEN finder->'steps' ELSE "
    f"(CASE WHEN jsonb_array_length(finder->'steps') >= {_LOOKUP_STEP_LIMIT} "
    "THEN (finder->'steps') - 0 ELSE COALESCE(finder->'steps', '[]'::jsonb) END) "
    "|| jsonb_build_array(%s::jsonb) END)"
)


def _lookup_step(action, progress):
    # 有公开说明时随同原动作保存；旧记录与没有模型文案的动作仍可直接读取。
    return {"action": action, "text": progress} if progress else action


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
            "INSERT INTO agent.conversations(id,channel,account_id,title_after) "
            "VALUES (%s,%s,%s,0) RETURNING *",
            (uuid4(), self.channel or "web", self.visitor),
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
            "SELECT c.*, (c.title_after IS NOT NULL AND NOT c.paused AND EXISTS "
            "(SELECT 1 FROM agent.inbox i WHERE i.conversation_id=c.id "
            "AND i.kind='user' AND i.seq>c.title_after)) AS title_pending "
            "FROM agent.conversations c WHERE (deleted_at IS NOT NULL)=%s "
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
            "UPDATE agent.conversations SET title=%s,custom_title=true,title_after=NULL "
            "WHERE id=%s AND deleted_at IS NULL AND channel=COALESCE(%s,channel) "
            "AND account_id IS NOT DISTINCT FROM COALESCE(%s,account_id) RETURNING *",
            (title, cid, self.channel, self.visitor),
            one=True,
        )
        if not row:
            raise LookupError("会话不存在")
        return row

    def title_inputs(self, limit):
        # 每个会话只取第一条尚未判断主题的用户消息，不读取回复、任务或检查点。
        return self.query(
            "SELECT c.id,c.title_after,i.seq,i.content,i.media_ids FROM agent.conversations c "
            "JOIN agent.inbox i ON i.seq=(SELECT m.seq FROM agent.inbox m "
            "WHERE m.conversation_id=c.id AND m.kind='user' AND m.seq>c.title_after "
            "ORDER BY m.seq LIMIT 1) "
            "WHERE c.title_after IS NOT NULL AND NOT c.custom_title AND c.deleted_at IS NULL "
            "AND NOT c.paused AND c.channel=%s AND c.account_id=%s ORDER BY i.seq LIMIT %s",
            (self.channel, self.visitor, limit),
        )

    def finish_title(self, row, title, *, defer=False):
        # 仅无主题时推进到下一条。手动改名、删除或其他进程先提交后，迟到的结果无效。
        return self.query(
            "UPDATE agent.conversations SET title=COALESCE(%s,title),title_after=%s "
            "WHERE id=%s AND channel=%s AND account_id=%s AND title_after=%s "
            "AND NOT custom_title AND deleted_at IS NULL RETURNING id",
            (
                title,
                row["seq"] if defer else None,
                row["id"],
                self.channel,
                self.visitor,
                row["title_after"],
            ),
            one=True,
        )

    def archive(self, cid):
        # 与 finish 的行锁串行化；即使模型仍在返回，也不能提交删除后的回复。
        row = self.query(
            "UPDATE agent.conversations "
            "SET deleted_at=COALESCE(deleted_at,clock_timestamp()),paused=true,title_after=NULL "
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
            # 文件可按内容复用，每次选择仍占一个附件位置。
            media_ids = [str(UUID(str(x))) for x in media_ids]
            if media_ids and (
                kind != "user"
                or len(media_ids) > 4
                or cur.execute(
                    "SELECT count(*) AS n FROM agent.media WHERE conversation_id=%s AND id=ANY(%s)",
                    (cid, [UUID(x) for x in media_ids]),
                ).fetchone()["n"]
                != len(set(media_ids))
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
                    "last_error=NULL,title=CASE WHEN title_after=0 AND title='新会话' AND "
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
            "AND c.account_id=COALESCE(%s,c.account_id) "
            "AND c.deleted_at IS NULL AND NOT i.cancelled "
            "AND i.finder->>'kind' IN ('book_lookup','general_task') "
            "AND i.finder->>'phase' IN ('pending','running') ORDER BY i.updated_at LIMIT 50",
            (self.visitor,),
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
                    Jsonb("preparing"),
                    Jsonb("preparing"),
                    iid,
                    cid,
                ),
            ).fetchone()

    def set_lookup_activity(self, cid, iid, revision, claim, activity, progress=""):
        step = Jsonb(_lookup_step(activity, progress))
        # 同一任务可被修订或重领，旧执行的进度也必须通过版本和领取凭据校验。
        return (
            self.query(
                f"UPDATE agent.items SET finder=finder || %s || {_APPEND_LOOKUP_STEP} "
                "WHERE conversation_id=%s AND id=%s "
                "AND revision=%s AND NOT cancelled "
                "AND finder->>'kind' IN ('book_lookup','general_task') "
                "AND finder->>'phase'='running' AND finder->>'claim'=%s RETURNING id",
                (Jsonb({"activity": activity}), step, step, cid, iid, revision, claim),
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
                    Jsonb(_lookup_step(report["status"], report.get("progress"))),
                    Jsonb(_lookup_step(report["status"], report.get("progress"))),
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

    def finish(self, cid, seq, content, candidates, images=()):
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
            if content:
                cur.execute(
                    "INSERT INTO agent.outbox"
                    "(id,conversation_id,input_seq,content,candidates,images,state) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING id",
                    (
                        uuid5(UUID(str(cid)), f"reply:{seq}"),
                        cid,
                        seq,
                        content,
                        Jsonb(candidates),
                        Jsonb(list(images)),
                        "sent",
                    ),
                ).fetchone()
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
            "AND c.account_id IS NOT DISTINCT FROM COALESCE(%s,c.account_id) "
            "AND (retry_at IS NULL OR retry_at<=now()) AND EXISTS "
            "(SELECT 1 FROM agent.inbox i WHERE i.conversation_id=c.id "
            "AND i.seq>c.processed_seq) ORDER BY created_at LIMIT 100",
            (self.channel, self.visitor),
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
