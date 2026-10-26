"""网盘发布记录的短事务；分享链接与提取码仅保存在受控数据库，不写日志。"""

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb


class DeliveryRepository:
    def __init__(self, pool):
        self.pool = pool

    def get(self, file_id):
        with self.pool.connection() as conn:
            return (
                conn.cursor(row_factory=dict_row)
                .execute(
                    "SELECT * FROM bookfinder.file_publications WHERE file_asset_id=%s", (file_id,)
                )
                .fetchone()
            )

    def save_upload(self, file_id, identity):
        with self.pool.connection() as conn:
            conn.execute(
                """INSERT INTO bookfinder.file_publications(file_asset_id, remote_identity)
                VALUES (%s,%s) ON CONFLICT(file_asset_id) DO UPDATE SET
                remote_identity=EXCLUDED.remote_identity, share_state='NONE', share=NULL,
                share_period=NULL, share_expires_at=NULL, updated_at=clock_timestamp()""",
                (file_id, Jsonb(identity)),
            )

    def begin_share(self, file_id, period):
        with self.pool.connection() as conn:
            conn.execute(
                """UPDATE bookfinder.file_publications SET share_state='CREATING',
                share=NULL, share_period=%s, share_expires_at=NULL,
                updated_at=clock_timestamp() WHERE file_asset_id=%s""",
                (period, file_id),
            )

    def complete_share(self, file_id, share, expires_at):
        with self.pool.connection() as conn:
            conn.execute(
                """UPDATE bookfinder.file_publications SET share_state='READY',
                share=%s, share_expires_at=%s, updated_at=clock_timestamp()
                WHERE file_asset_id=%s""",
                (Jsonb(share), expires_at, file_id),
            )

    def uncertain(self, file_id):
        with self.pool.connection() as conn:
            conn.execute(
                """UPDATE bookfinder.file_publications SET share_state='UNKNOWN',
                share=NULL, share_expires_at=NULL, updated_at=clock_timestamp()
                WHERE file_asset_id=%s AND share_state='CREATING'""",
                (file_id,),
            )

    def reset_share(self, file_id):
        with self.pool.connection() as conn:
            return (
                conn.execute(
                    """UPDATE bookfinder.file_publications SET share_state='NONE',
                share=NULL, share_period=NULL, share_expires_at=NULL,
                updated_at=clock_timestamp() WHERE file_asset_id=%s
                AND share_state IN ('UNKNOWN','CREATING','READY')""",
                    (file_id,),
                ).rowcount
                == 1
            )
