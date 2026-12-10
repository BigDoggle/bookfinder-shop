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
-- console 只表示当前工作台这条店主测试路线；其他渠道按正式付款处理。
ALTER TABLE agent.conversations ADD COLUMN IF NOT EXISTS channel text NOT NULL DEFAULT 'console';
ALTER TABLE agent.conversations ADD COLUMN IF NOT EXISTS account_id text;
ALTER TABLE agent.conversations ADD COLUMN IF NOT EXISTS external_chat_id text;
ALTER TABLE agent.conversations ADD COLUMN IF NOT EXISTS external_peer_id text;
-- 仅连接器写入：商品绑定和首次接管时间。空值表示未通过业务准入。
ALTER TABLE agent.conversations ADD COLUMN IF NOT EXISTS channel_scope jsonb NOT NULL DEFAULT '{}';
CREATE TABLE IF NOT EXISTS agent.xianyu_admission_accounts (
    account_id text PRIMARY KEY,
    accept_since_ms bigint NOT NULL CHECK (accept_since_ms > 0)
);
-- 临时核验失败只留重新查询所需的引用，不保存未准入聊天正文或图片。
CREATE TABLE IF NOT EXISTS agent.xianyu_pending_inputs (
    account_id text NOT NULL,
    chat_id text NOT NULL,
    peer_id text NOT NULL,
    first_ms bigint NOT NULL,
    attempts integer NOT NULL DEFAULT 0,
    retry_at timestamptz NOT NULL DEFAULT now(),
    last_error text,
    PRIMARY KEY(account_id,chat_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS conversations_channel_chat
    ON agent.conversations(channel,account_id,external_chat_id);
CREATE INDEX IF NOT EXISTS conversations_web_visitor
    ON agent.conversations(account_id,created_at DESC) WHERE channel='web';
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
DROP INDEX IF EXISTS agent.items_lookup_due;
CREATE INDEX IF NOT EXISTS items_web_task_due ON agent.items(updated_at)
    WHERE finder->>'kind' IN ('book_lookup','general_task') AND NOT cancelled
    AND finder->>'phase' IN ('pending','running');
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
-- 工作台落库即展示；真实平台先排队，按图文部分记录回执及发送不确定状态。
ALTER TABLE agent.outbox ADD COLUMN IF NOT EXISTS delivery jsonb NOT NULL DEFAULT '[]';
ALTER TABLE agent.outbox ADD COLUMN IF NOT EXISTS checkout_ids uuid[] NOT NULL DEFAULT '{}';
ALTER TABLE agent.outbox ADD COLUMN IF NOT EXISTS send_attempts integer NOT NULL DEFAULT 0;
ALTER TABLE agent.outbox ADD COLUMN IF NOT EXISTS retry_at timestamptz;
ALTER TABLE agent.outbox DROP CONSTRAINT IF EXISTS outbox_state_check;
ALTER TABLE agent.outbox ADD CONSTRAINT outbox_state_check
    CHECK (state IN ('pending','sending','sent','unknown','failed','superseded'));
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
ALTER TABLE agent.checkouts DROP CONSTRAINT IF EXISTS checkouts_payment_kind_check;
ALTER TABLE agent.checkouts ADD CONSTRAINT checkouts_payment_kind_check
    CHECK (payment_kind IS NULL OR payment_kind IN ('simulated','xianyu'));
-- 只保存付款核验必需的订单事实，不保存地址、电话或平台原始响应。
CREATE TABLE IF NOT EXISTS agent.xianyu_orders (
    account_id text NOT NULL,
    order_id text NOT NULL,
    buyer_id text,
    listing_id text,
    quantity integer NOT NULL DEFAULT 0 CHECK (quantity>=0),
    amount_cents bigint NOT NULL DEFAULT 0 CHECK (amount_cents>=0),
    state text NOT NULL DEFAULT 'unknown'
        CHECK (state IN ('unknown','unpaid','paid','unavailable','excluded')),
    checked_at timestamptz,
    failures integer NOT NULL DEFAULT 0,
    last_error text,
    PRIMARY KEY(account_id,order_id)
);
ALTER TABLE agent.xianyu_orders ADD COLUMN IF NOT EXISTS failures integer NOT NULL DEFAULT 0;
-- 发货是订单级事实，与聊天链接交付分别记录；sending/unknown 禁止盲目重写。
ALTER TABLE agent.xianyu_orders ADD COLUMN IF NOT EXISTS shipping_state text NOT NULL DEFAULT 'pending'
    CHECK (shipping_state IN ('pending','sending','unknown','shipped','blocked'));
ALTER TABLE agent.xianyu_orders ADD COLUMN IF NOT EXISTS shipping_attempts integer NOT NULL DEFAULT 0;
ALTER TABLE agent.xianyu_orders ADD COLUMN IF NOT EXISTS shipping_checked_at timestamptz;
ALTER TABLE agent.xianyu_orders ADD COLUMN IF NOT EXISTS shipping_error text;
-- 固定总价及对应结算快照；平台购买数量仍保留原值，不能拿改价金额猜交付份数。
ALTER TABLE agent.xianyu_orders ADD COLUMN IF NOT EXISTS price_quote jsonb;
-- 每笔已发货订单只触发一轮恢复上架，不复制商品正文、图片或地址。
CREATE TABLE IF NOT EXISTS agent.xianyu_listings (
    account_id text NOT NULL,
    listing_id text NOT NULL,
    order_id text NOT NULL,
    state text NOT NULL CHECK (state IN ('pending','applying','available','unknown','blocked','reviewing')),
    template_hash char(64),
    checked_at timestamptz,
    last_error text,
    PRIMARY KEY(account_id,listing_id)
);
ALTER TABLE agent.xianyu_listings DROP CONSTRAINT IF EXISTS xianyu_listings_state_check;
ALTER TABLE agent.xianyu_listings ADD CONSTRAINT xianyu_listings_state_check
    CHECK (state IN ('pending','applying','available','unknown','blocked','reviewing'));
-- 一条结算是一份找书服务；上下册共用一条结算。订单数量控制可分配份数。
CREATE TABLE IF NOT EXISTS agent.xianyu_payment_allocations (
    checkout_id uuid PRIMARY KEY REFERENCES agent.checkouts(id),
    account_id text NOT NULL,
    order_id text NOT NULL,
    FOREIGN KEY(account_id,order_id) REFERENCES agent.xianyu_orders(account_id,order_id)
);
-- 调试页读取已持久化的 sent 消息即为交付；接店铺时再实现真实发送回执。

-- 购买意图独立于找书确认：仅保存客户选择的事项版本和依据消息。
ALTER TABLE agent.conversations ADD COLUMN IF NOT EXISTS purchase_intent jsonb;
-- 补发不重置首次交付时间，不重复消费订单份数。
ALTER TABLE agent.checkouts ADD COLUMN IF NOT EXISTS resend_seq bigint NOT NULL DEFAULT 0;
ALTER TABLE agent.checkouts ADD COLUMN IF NOT EXISTS last_resend_seq bigint NOT NULL DEFAULT 0;
ALTER TABLE agent.checkouts ADD COLUMN IF NOT EXISTS support_case jsonb;
-- 保留交付资格以外的阶段，供售后核查；未知阶段不猜测。
ALTER TABLE agent.xianyu_orders ADD COLUMN IF NOT EXISTS trade_phase text NOT NULL DEFAULT 'unknown';
-- 只表示曾核验到付款，不代表当前可交付；退款后也保留原客户的聊天资格。
ALTER TABLE agent.xianyu_orders ADD COLUMN IF NOT EXISTS paid_seen_at timestamptz;
UPDATE agent.xianyu_orders SET paid_seen_at=COALESCE(checked_at,now())
    WHERE paid_seen_at IS NULL AND (state='paid' OR trade_phase IN ('shipped','completed'));
ALTER TABLE agent.checkouts ADD COLUMN IF NOT EXISTS delivery_requested_seq bigint NOT NULL DEFAULT 0;
