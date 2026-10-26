-- 每份资产只保留当前网盘发布状态；订单和客户交付由后续履约模块拥有。
CREATE TABLE IF NOT EXISTS bookfinder.file_publications (
    file_asset_id uuid PRIMARY KEY REFERENCES bookfinder.file_assets(id),
    remote_identity jsonb NOT NULL CHECK (jsonb_typeof(remote_identity) = 'object'),
    share_state text NOT NULL DEFAULT 'NONE'
        CHECK (share_state IN ('NONE', 'CREATING', 'READY', 'UNKNOWN')),
    share jsonb CHECK (share IS NULL OR jsonb_typeof(share) = 'object'),
    share_period integer CHECK (share_period IN (1, 7, 30)),
    share_expires_at timestamptz,
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK ((share_state = 'READY') = (share IS NOT NULL AND share_expires_at IS NOT NULL))
);
