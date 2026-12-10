"""将一次停写后的网页业务数据和 LangGraph 检查点复制到 SQLite。"""

import argparse
import json
import os
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from uuid import UUID

from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.checkpoint.sqlite import SqliteSaver
from psycopg import connect, sql
from psycopg.rows import dict_row

from bookfinder_shop.agent.repository import WEB_TASK_KINDS
from bookfinder_shop.agent.sqlite_repository import JSON_FIELDS, SQLiteWebRepository, json_text

TABLES = ("conversations", "inbox", "media", "items", "outbox")


def sqlite_value(name, value):
    if value is not None and name in JSON_FIELDS:
        return json_text(value)
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, datetime):
        return value.timestamp()
    return value


def copy_business(pg, db):
    counts = {}
    threads = []
    for table in TABLES:
        columns = [column[1] for column in db.execute(f"PRAGMA table_info({table})")]
        where = (
            " WHERE s.channel='web' AND s.account_id IS NOT NULL"
            if table == "conversations"
            else " JOIN agent.conversations c ON c.id=s.conversation_id"
            " WHERE c.channel='web' AND c.account_id IS NOT NULL"
        )
        query = sql.SQL("SELECT {} FROM agent.{} s{}").format(
            sql.SQL(",").join(sql.Identifier("s", name) for name in columns),
            sql.Identifier(table),
            sql.SQL(where),
        )
        values = pg.execute(query).fetchall()
        placeholders = ",".join("?" for _ in columns)
        db.executemany(
            f"INSERT INTO {table} ({','.join(columns)}) VALUES ({placeholders})",
            ([sqlite_value(column, row[column]) for column in columns] for row in values),
        )
        counts[table] = len(values)
        if table == "conversations":
            threads.extend(str(row["id"]) for row in values)
        elif table == "items":
            threads.extend(
                f"lookup:{row['id']}"
                for row in values
                if (row["finder"] or {}).get("kind") in WEB_TASK_KINDS
            )
    if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise ValueError("业务表存在缺失的关联记录")
    return counts, threads


def copy_checkpoints(pg, target, threads):
    source = PostgresSaver(pg)
    count = 0
    with SqliteSaver.from_conn_string(str(target)) as saver:
        saver.setup()
        for thread in threads:
            for row in source.list({"configurable": {"thread_id": thread}}):
                expected = row.config["configurable"]
                parent = row.parent_config or {
                    "configurable": {
                        "thread_id": expected["thread_id"],
                        "checkpoint_ns": expected["checkpoint_ns"],
                    }
                }
                config = saver.put(parent, row.checkpoint, row.metadata, {})
                if config["configurable"] != expected:
                    raise ValueError("检查点标识迁移不一致")
                writes = {}
                for task, channel, value in row.pending_writes or ():
                    writes.setdefault(task, []).append((channel, value))
                for task, values in writes.items():
                    saver.put_writes(config, values, task)
                count += 1
        if saver.conn.execute("SELECT count(*) FROM checkpoints").fetchone()[0] != count:
            raise ValueError("迁移后的检查点数量不符")
    return count


def migrate(directory):
    if directory.is_symlink() or not directory.is_dir() or any(directory.iterdir()):
        raise ValueError("目标必须是新的空目录")
    path = directory / "web.sqlite3"
    checkpoints = path.with_name(path.name + ".checkpoints")
    SQLiteWebRepository(path).initialize()
    # 单一只读快照保证业务记录和检查点来自相同的源版本。
    with connect(
        os.environ["BOOKFINDER_DATABASE_URL"],
        row_factory=dict_row,
        options="-c search_path=agent_checkpoints,public",
    ) as pg:
        pg.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("PRAGMA foreign_keys=ON")
            counts, threads = copy_business(pg, db)
        counts["checkpoints"] = copy_checkpoints(pg, checkpoints, threads)
    for database in (path, checkpoints):
        with closing(sqlite3.connect(database)) as db:
            if db.execute("PRAGMA integrity_check").fetchone() != ("ok",):
                raise ValueError("SQLite 完整性校验失败")
    return counts


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="一次性迁移用的空目录")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        print(json.dumps(migrate(args.directory)))
    except Exception as exc:
        # 数据库或序列化错误可能带账号连接参数及会话内容。
        raise SystemExit(f"SQLite 迁移失败：{type(exc).__name__}") from None
