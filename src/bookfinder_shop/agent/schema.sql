-- Agent 记录与下载模块分开；PG 原生检查点由官方 saver 自行初始化。
CREATE SCHEMA IF NOT EXISTS agent;
-- 检查点使用应用自有命名空间，不要求向 public 授予建表权限。
CREATE SCHEMA IF NOT EXISTS agent_checkpoints;
CREATE TABLE IF NOT EXISTS agent.conversations (
    id uuid PRIMARY KEY,
    title text NOT NULL DEFAULT '新会话',
    paused boolean NOT NULL DEFAULT false,
    processed_seq bigint NOT NULL DEFAULT 0,
    failure_count integer NOT NULL DEFAULT 0,
    retry_at timestamptz,
    last_error text,
    created_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE agent.conversations ADD COLUMN IF NOT EXISTS deleted_at timestamptz;
ALTER TABLE agent.conversations ADD COLUMN IF NOT EXISTS custom_title boolean NOT NULL DEFAULT false;
CREATE TABLE IF NOT EXISTS agent.inbox (
    seq bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    conversation_id uuid NOT NULL REFERENCES agent.conversations(id),
    external_id text NOT NULL,
    kind text NOT NULL CHECK (kind IN ('user','result')),
    content text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE(conversation_id, external_id)
);
CREATE INDEX IF NOT EXISTS inbox_conversation_seq ON agent.inbox(conversation_id,seq);
ALTER TABLE agent.inbox ADD COLUMN IF NOT EXISTS media_ids jsonb NOT NULL DEFAULT '[]';
CREATE TABLE IF NOT EXISTS agent.media (
    id uuid PRIMARY KEY,
    conversation_id uuid NOT NULL REFERENCES agent.conversations(id),
    kind text NOT NULL CHECK (kind IN ('upload','pdf_page')),
    sha256 char(64) NOT NULL CHECK (sha256 ~ '^[a-f0-9]{64}$'),
    width integer NOT NULL CHECK (width > 0 AND width <= 1600),
    height integer NOT NULL CHECK (height > 0 AND height <= 1600),
    size_bytes integer NOT NULL CHECK (size_bytes > 0 AND size_bytes <= 10485760),
    binding jsonb NOT NULL DEFAULT '{}',
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS media_conversation ON agent.media(conversation_id);
CREATE TABLE IF NOT EXISTS agent.items (
    id uuid PRIMARY KEY,
    conversation_id uuid NOT NULL REFERENCES agent.conversations(id),
    expected jsonb NOT NULL,
    revision integer NOT NULL DEFAULT 1,
    operation_id text NOT NULL,
    candidates jsonb NOT NULL DEFAULT '[]',
    selections jsonb NOT NULL DEFAULT '[]',
    confirmed jsonb,
    cancelled boolean NOT NULL DEFAULT false,
    waiting boolean NOT NULL DEFAULT true,
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE(conversation_id,operation_id)
);
CREATE INDEX IF NOT EXISTS items_conversation ON agent.items(conversation_id);
-- 兼容本地首轮联调已创建的表；本次只增加等待标记，不改下载业务表。
ALTER TABLE agent.items ADD COLUMN IF NOT EXISTS waiting boolean NOT NULL DEFAULT true;
-- 找书子任务的 thread、阶段和代次；不复制下载进度。
ALTER TABLE agent.items ADD COLUMN IF NOT EXISTS finder jsonb;
CREATE TABLE IF NOT EXISTS agent.outbox (
    id uuid PRIMARY KEY,
    conversation_id uuid NOT NULL REFERENCES agent.conversations(id),
    input_seq bigint NOT NULL,
    content text NOT NULL,
    candidates jsonb NOT NULL DEFAULT '[]',
    state text NOT NULL CHECK (state IN ('sent','superseded')),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE(conversation_id,input_seq)
);
ALTER TABLE agent.outbox ADD COLUMN IF NOT EXISTS images jsonb NOT NULL DEFAULT '[]';
-- 测试结算绑定具体需求版本及文件集合；不会写入真实支付事实。
CREATE TABLE IF NOT EXISTS agent.checkouts (
    id uuid PRIMARY KEY,
    conversation_id uuid NOT NULL REFERENCES agent.conversations(id),
    item_id uuid NOT NULL REFERENCES agent.items(id),
    revision integer NOT NULL,
    selection_key char(64) NOT NULL,
    file_ids jsonb NOT NULL,
    ready_at timestamptz,
    paid_at timestamptz,
    payment_kind text CHECK (payment_kind IS NULL OR payment_kind='simulated'),
    delivered_at timestamptz,
    attempts integer NOT NULL DEFAULT 0,
    retry_at timestamptz,
    last_error text,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE(item_id,revision,selection_key)
);
CREATE INDEX IF NOT EXISTS checkouts_conversation ON agent.checkouts(conversation_id);
-- 调试页读取已持久化的 sent 消息即为交付；接店铺时再实现真实发送回执。
