-- SQLite 只持久化网页入口的业务数据，模型检查点由 LangGraph 另外维护。
CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '新会话',
    paused INTEGER NOT NULL DEFAULT 0,
    processed_seq INTEGER NOT NULL DEFAULT 0,
    failure_count INTEGER NOT NULL DEFAULT 0,
    retry_at REAL,
    last_error TEXT,
    created_at REAL NOT NULL DEFAULT (now()),
    deleted_at REAL,
    custom_title INTEGER NOT NULL DEFAULT 0,
    channel TEXT NOT NULL DEFAULT 'web' CHECK (channel='web'),
    account_id TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS conversations_visitor ON conversations(account_id,created_at DESC);
CREATE TABLE IF NOT EXISTS inbox (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL REFERENCES conversations(id),
    external_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('user','result')),
    content TEXT NOT NULL,
    created_at REAL NOT NULL DEFAULT (now()),
    media_ids TEXT NOT NULL DEFAULT '[]',
    UNIQUE(conversation_id,external_id)
);
CREATE INDEX IF NOT EXISTS inbox_conversation_seq ON inbox(conversation_id,seq);
CREATE TABLE IF NOT EXISTS media (
    id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL REFERENCES conversations(id),
    kind TEXT NOT NULL CHECK (kind IN ('upload','pdf_page')),
    sha256 TEXT NOT NULL CHECK (length(sha256)=64),
    width INTEGER NOT NULL CHECK (width BETWEEN 1 AND 1600),
    height INTEGER NOT NULL CHECK (height BETWEEN 1 AND 1600),
    size_bytes INTEGER NOT NULL CHECK (size_bytes BETWEEN 1 AND 10485760),
    binding TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL DEFAULT (now())
);
CREATE INDEX IF NOT EXISTS media_conversation ON media(conversation_id);
CREATE TABLE IF NOT EXISTS items (
    id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL REFERENCES conversations(id),
    expected TEXT NOT NULL DEFAULT '{}',
    revision INTEGER NOT NULL DEFAULT 1,
    operation_id TEXT NOT NULL,
    candidates TEXT NOT NULL DEFAULT '[]',
    selections TEXT NOT NULL DEFAULT '[]',
    confirmed TEXT,
    cancelled INTEGER NOT NULL DEFAULT 0,
    waiting INTEGER NOT NULL DEFAULT 1,
    updated_at REAL NOT NULL DEFAULT (now()),
    finder TEXT,
    UNIQUE(conversation_id,operation_id)
);
CREATE INDEX IF NOT EXISTS items_conversation ON items(conversation_id,updated_at);
DROP INDEX IF EXISTS items_lookup_due;
CREATE INDEX IF NOT EXISTS items_web_task_due ON items(updated_at)
    WHERE finder->>'kind' IN ('book_lookup','general_task') AND NOT cancelled
    AND finder->>'phase' IN ('pending','running');
CREATE TABLE IF NOT EXISTS outbox (
    id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL REFERENCES conversations(id),
    input_seq INTEGER NOT NULL,
    content TEXT NOT NULL,
    candidates TEXT NOT NULL DEFAULT '[]',
    state TEXT NOT NULL CHECK (state IN ('sent','superseded')),
    created_at REAL NOT NULL DEFAULT (now()),
    images TEXT NOT NULL DEFAULT '[]',
    UNIQUE(conversation_id,input_seq)
);
