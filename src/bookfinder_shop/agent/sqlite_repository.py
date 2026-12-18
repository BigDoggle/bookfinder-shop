"""网页业务存储。事务写入走 WAL，模型与书源请求均在事务外执行。"""

import hashlib
import json
import sqlite3
import time
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from importlib.resources import files
from pathlib import Path
from uuid import UUID, uuid5

import portalocker

from ..books.storage import FileStore
from .repository import (
    BOOK_LOOKUP,
    GENERAL_TASK,
    WEB_TASK_KINDS,
    AgentRepository,
    _lookup_step,
    _lookup_steps,
    has_task_result,
    selected_messages,
    web_task_operation,
)

JSON_FIELDS = frozenset(
    {
        "media_ids",
        "finder",
        "expected",
        "candidates",
        "binding",
        "images",
        "steps",
        "request_seq",
    }
)
TIMES = frozenset({"created_at", "updated_at", "retry_at", "deleted_at"})
FLAGS = frozenset({"paused", "custom_title", "cancelled", "waiting"})


def json_text(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def row_factory(cursor, values):
    row = {column[0]: value for column, value in zip(cursor.description, values, strict=True)}
    for name, value in row.items():
        if value is None:
            continue
        if name in JSON_FIELDS:
            row[name] = json.loads(value) if isinstance(value, str) else value
        elif name in TIMES:
            row[name] = datetime.fromtimestamp(value, UTC)
        elif name in FLAGS:
            row[name] = bool(value)
        elif name in {"id", "conversation_id"}:
            row[name] = UUID(value)
    return row


class SQLiteWebRepository(AgentRepository):
    def __init__(self, path: Path, *, visitor=None):
        self.path = path.resolve()
        self.channel = "web"
        self.visitor = visitor
        self.locks = FileStore(self.path.parent / (self.path.name + "-locks"))

    def for_visitor(self, visitor):
        return SQLiteWebRepository(self.path, visitor=visitor)

    @contextmanager
    def connection(self, *, write=False):
        with closing(sqlite3.connect(self.path, timeout=10)) as conn, conn:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.create_function("now", 0, time.time)
            conn.create_function("clock_timestamp", 0, time.time)
            conn.row_factory = row_factory
            if write:
                # 在读取当前版本前预订写锁，避免读取后升级锁导致立即失败或丢失更新。
                conn.execute("BEGIN IMMEDIATE")
            yield conn

    def initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as conn:
            conn.execute("PRAGMA journal_mode=WAL").fetchone()
            conn.executescript(files(__package__).joinpath("sqlite_schema.sql").read_text("utf-8"))
            # 旧会话保留原名。只有升级后创建的会话会主动设置命名游标。
            conn.execute("BEGIN IMMEDIATE")
            columns = conn.execute("PRAGMA table_info(conversations)").fetchall()
            if not any(column["name"] == "title_after" for column in columns):
                conn.execute("ALTER TABLE conversations ADD COLUMN title_after INTEGER")

    def query(self, sql, params=(), *, one=False):
        # 网页的通用单条语句只需要改绑定符与命名空间，数据库专用事务单独实现。
        with self.connection() as conn:
            cur = conn.execute(
                sql.replace("agent.", "").replace("%s", "?"),
                tuple(str(value) if isinstance(value, UUID) else value for value in params),
            )
            return cur.fetchone() if one else cur.fetchall() if cur.description else []

    def _active(self, conn, cid, *, allow_paused=True):
        return conn.execute(
            "SELECT * FROM conversations WHERE id=? AND deleted_at IS NULL "
            "AND account_id=COALESCE(?,account_id) AND (? OR NOT paused)",
            (cid, self.visitor, allow_paused),
        ).fetchone()

    def restore(self, cid, *, window=None):
        cutoff = time.time() - window.total_seconds() if window is not None else None
        row = self.query(
            "UPDATE conversations SET deleted_at=NULL,paused=1 WHERE id=? "
            "AND deleted_at IS NOT NULL AND account_id=COALESCE(?,account_id) "
            "AND (? IS NULL OR deleted_at>?) RETURNING *",
            (cid, self.visitor, cutoff, cutoff),
            one=True,
        )
        if not row:
            raise LookupError("已删除会话不存在")
        return row

    def add_media(self, cid, mid, kind, digest, width, height, size, binding, publish):
        cid, mid = str(cid), str(mid)
        with self.connection(write=True) as conn:
            if not self._active(conn, cid):
                raise LookupError("会话不存在")
            existing = conn.execute("SELECT * FROM media WHERE id=?", (mid,)).fetchone()
            count = conn.execute(
                "SELECT count(*) AS n FROM media WHERE conversation_id=?", (cid,)
            ).fetchone()["n"]
            if count >= 100 and not existing:
                return None
            publish()
            return (
                existing
                or conn.execute(
                    "INSERT INTO media(id,conversation_id,kind,sha256,width,height,"
                    "size_bytes,binding) "
                    "VALUES (?,?,?,?,?,?,?,?) RETURNING *",
                    (mid, cid, kind, digest, width, height, size, json_text(binding)),
                ).fetchone()
            )

    def receive(self, cid, external_id, content, kind="user", media_ids=()):
        cid = str(cid)
        # 附件按用户选择的顺序保存，重复选图只复用文件，不合并展示位置。
        media_ids = [str(UUID(str(value))) for value in media_ids]
        with self.connection(write=True) as conn:
            if not self._active(conn, cid):
                raise LookupError("会话不存在")
            if media_ids and (
                kind != "user"
                or len(media_ids) > 4
                or conn.execute(
                    "SELECT count(*) AS n FROM media WHERE conversation_id=? "
                    "AND id IN (SELECT value FROM json_each(?))",
                    (cid, json_text(media_ids)),
                ).fetchone()["n"]
                != len(set(media_ids))
            ):
                raise ValueError("图片不属于当前会话")
            row = conn.execute(
                "INSERT INTO inbox(conversation_id,external_id,kind,content,media_ids) "
                "VALUES (?,?,?,?,?) ON CONFLICT DO NOTHING RETURNING *",
                (cid, external_id, kind, content, json_text(media_ids)),
            ).fetchone()
            if row and kind == "user":
                conn.execute(
                    "UPDATE conversations SET failure_count=0,retry_at=NULL,last_error=NULL,"
                    "title=CASE WHEN title_after=0 AND title='新会话' AND NOT custom_title "
                    "THEN ? ELSE title END "
                    "WHERE id=?",
                    (content[:28] or "图片找书", cid),
                )
            return row

    @staticmethod
    def _lookup(conn, cid, iid):
        return conn.execute(
            "SELECT * FROM items WHERE conversation_id=? AND id=? "
            "AND NOT cancelled AND finder->>'kind' IN ('book_lookup','general_task')",
            (cid, str(iid)),
        ).fetchone()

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
        cid = str(cid)
        with self.connection(write=True) as conn:
            if not self._active(conn, cid, allow_paused=False):
                raise LookupError("会话已暂停或不存在")
            if conn.execute(
                "SELECT 1 FROM inbox WHERE conversation_id=? AND kind='user' AND seq>? LIMIT 1",
                (cid, seen_seq),
            ).fetchone():
                raise ValueError("NEW_INPUT_PENDING")
            item = self._lookup(conn, cid, iid) if iid else None
            if iid and (not item or item["revision"] != revision):
                raise ValueError("LOOKUP_STALE")
            selected = selected_messages(message_seqs, message_seq, item["finder"] if item else {})
            if selected and conn.execute(
                "SELECT count(*) AS n FROM inbox WHERE conversation_id=? AND kind='user' "
                "AND seq<=? AND seq IN (SELECT value FROM json_each(?))",
                (cid, seen_seq, json_text(selected)),
            ).fetchone()["n"] != len(selected):
                raise ValueError("任务只能关联当前对话里已经收到的用户消息")
            message_seq = message_seq or (selected[-1] if message_seqs and selected else None)
            anchor = conn.execute(
                "SELECT seq FROM inbox WHERE conversation_id=? AND kind='user' "
                "AND seq<=? AND (? IS NULL OR seq=?) ORDER BY seq DESC LIMIT 1",
                (cid, seen_seq, message_seq, message_seq),
            ).fetchone()
            if message_seq is not None and not anchor:
                raise ValueError("任务只能关联当前对话里已经收到的用户消息")
            request_seq = anchor["seq"] if anchor else None
            finder = item["finder"] if item else {}
            kind = finder.get("kind") or kind or GENERAL_TASK
            previous_scope = finder.get("book_link_only", kind == BOOK_LOOKUP)
            if book_link_only is None:
                book_link_only = previous_scope
            if kind not in WEB_TASK_KINDS or (item and kind != finder["kind"]):
                raise ValueError("任务类型不能变更")
            if instruction is None:
                if not item:
                    raise ValueError("取消必须指定当前任务")
                finder["steps"] = _lookup_steps(finder, "cancelled")
                if request_seq:
                    finder["request_seq"] = request_seq
                return conn.execute(
                    "UPDATE items SET cancelled=1,waiting=0,revision=revision+1,finder=?,"
                    "updated_at=now() WHERE id=? RETURNING *",
                    (json_text(finder), str(iid)),
                ).fetchone()

            refs = (
                list(dict.fromkeys(map(str, image_ids)))
                if image_ids is not None
                else finder.get("image_ids", [])
            )
            if len(refs) > 4 or (
                refs
                and conn.execute(
                    "SELECT count(DISTINCT m.id) AS n FROM inbox i JOIN json_each(i.media_ids) j "
                    "JOIN media m ON m.id=j.value AND m.conversation_id=i.conversation_id "
                    "WHERE i.conversation_id=? AND i.kind='user' AND m.kind='upload' AND i.seq<=? "
                    "AND m.id IN (SELECT value FROM json_each(?))",
                    (cid, seen_seq, json_text(refs)),
                ).fetchone()["n"]
                != len(refs)
            ):
                raise ValueError("图片须出现在当前对话已接收的用户消息中")
            if (
                item
                and (finder.get("instruction"), finder.get("image_ids")) == (instruction, refs)
                and finder.get("message_seqs", []) == selected
                and finder.get("request_seq") == request_seq
                and book_link_only == previous_scope
                and finder.get("status") != "unavailable"
            ):
                return item
            task = {
                "kind": kind,
                "book_link_only": book_link_only,
                "phase": "pending",
                "instruction": instruction,
                "image_ids": refs,
                "title": title or finder.get("title"),
                "request_seq": request_seq,
                "message_seqs": selected,
                "steps": _lookup_steps(finder, "updated" if item else "queued"),
            }
            if item:
                return conn.execute(
                    "UPDATE items SET expected='{}',finder=?,candidates='[]',waiting=1,"
                    "revision=revision+1,updated_at=now() WHERE id=? RETURNING *",
                    (json_text(task), str(iid)),
                ).fetchone()
            if kind == BOOK_LOOKUP:
                existing = conn.execute(
                    "SELECT * FROM items WHERE conversation_id=? AND NOT cancelled "
                    "AND finder->>'kind'='book_lookup' AND finder->>'instruction'=? "
                    "AND finder->'image_ids'=json(?) ORDER BY updated_at DESC LIMIT 1",
                    (cid, instruction, json_text(refs)),
                ).fetchone()
                if existing:
                    return existing
            operation = web_task_operation(
                kind, seen_seq, request_seq, instruction, refs, selected, book_link_only
            )
            return conn.execute(
                "INSERT INTO items(id,conversation_id,operation_id,finder) VALUES (?,?,?,?) "
                "ON CONFLICT(conversation_id,operation_id) DO UPDATE "
                "SET operation_id=excluded.operation_id RETURNING *",
                (str(uuid5(UUID(cid), operation)), cid, operation, json_text(task)),
            ).fetchone()

    def claim_lookup(self, cid, iid, claim):
        cid, iid = str(cid), str(iid)
        with self.connection(write=True) as conn:
            if not self._active(conn, cid, allow_paused=False):
                return None
            item = self._lookup(conn, cid, iid)
            if not item or item["finder"]["phase"] not in {"pending", "running"}:
                return None
            finder = item["finder"]
            finder.update(
                phase="running",
                claim=claim,
                activity="preparing",
                steps=_lookup_steps(finder, "preparing"),
            )
            return conn.execute(
                "UPDATE items SET finder=? WHERE id=? RETURNING *",
                (json_text(finder), iid),
            ).fetchone()

    @staticmethod
    def _claimed(item, revision, claim):
        return (
            item
            and item["revision"] == revision
            and item["finder"]["phase"] == "running"
            and item["finder"].get("claim") == claim
        )

    def set_lookup_activity(self, cid, iid, revision, claim, activity, progress=""):
        cid, iid = str(cid), str(iid)
        with self.connection(write=True) as conn:
            item = self._lookup(conn, cid, iid)
            if not self._claimed(item, revision, claim):
                return False
            finder = item["finder"]
            finder.update(
                steps=_lookup_steps(finder, _lookup_step(activity, progress)), activity=activity
            )
            conn.execute("UPDATE items SET finder=? WHERE id=?", (json_text(finder), iid))
            return True

    def report_lookup(self, cid, iid, revision, claim, report, candidates):
        cid, iid = str(cid), str(iid)
        with self.connection(write=True) as conn:
            item = self._lookup(conn, cid, iid)
            if not self._active(conn, cid) or not self._claimed(item, revision, claim):
                return None
            finder = item["finder"]
            finder.update(
                report,
                phase="reported",
                steps=_lookup_steps(finder, _lookup_step(report["status"], report.get("progress"))),
            )
            conn.execute(
                "UPDATE items SET finder=?,candidates=?,waiting=0,updated_at=now() WHERE id=?",
                (json_text(finder), json_text(candidates), iid),
            )
            event = {"item_id": iid, "revision": revision, "kind": finder["kind"], **report}
            return conn.execute(
                "INSERT INTO inbox(conversation_id,external_id,kind,content) "
                "VALUES (?,?,'result',?) ON CONFLICT DO NOTHING RETURNING seq",
                (cid, f"lookup:{iid}:{revision}", json_text(event)),
            ).fetchone()

    def finish(self, cid, seq, content, candidates, images=()):
        cid = str(cid)
        with self.connection(write=True) as conn:
            if (
                not self._active(conn, cid, allow_paused=False)
                or conn.execute(
                    "SELECT 1 FROM inbox WHERE conversation_id=? AND seq>? LIMIT 1",
                    (cid, seq),
                ).fetchone()
            ):
                return False
            for ref in candidates:
                iid, revision, candidate = ref.split(":")
                item = self._lookup(conn, cid, iid)
                if (
                    not item
                    or item["revision"] != int(revision)
                    or not has_task_result(item, candidate)
                ):
                    return False
            if content:
                conn.execute(
                    "INSERT INTO outbox(id,conversation_id,input_seq,content,candidates,"
                    "images,state) "
                    "VALUES (?,?,?,?,?,?,'sent') ON CONFLICT DO NOTHING",
                    (
                        str(uuid5(UUID(cid), f"reply:{seq}")),
                        cid,
                        seq,
                        content,
                        json_text(candidates),
                        json_text(list(images)),
                    ),
                )
            conn.execute(
                "UPDATE conversations SET processed_seq=?,failure_count=0,"
                "retry_at=NULL,last_error=NULL WHERE id=?",
                (seq, cid),
            )
            return True

    def fail(self, cid, code):
        self.query(
            "UPDATE conversations SET failure_count=failure_count+1,last_error=?,"
            "retry_at=now()+15 WHERE id=?",
            (code, cid),
        )

    def try_lock(self, cid):
        # 进程退出会释放文件锁，接手前不占用 SQLite 的写事务。
        lock = self.locks.lock("jobs", hashlib.sha256(str(cid).encode()).hexdigest())
        try:
            lock.acquire()
        except portalocker.exceptions.AlreadyLocked:
            return None
        return lock

    def unlock(self, lock, cid):
        lock.release()
