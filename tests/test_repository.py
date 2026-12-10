import os
import unittest

from psycopg_pool import ConnectionPool


@unittest.skipUnless(os.getenv("BOOKFINDER_TEST_DSN"), "需要隔离的 PostgreSQL 测试库")
class PostgresTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pool = ConnectionPool(
            os.environ["BOOKFINDER_TEST_DSN"],
            min_size=1,
            max_size=16,
            timeout=10,
            open=True,
        )
        cls.pool.wait(timeout=10)
        cls.addClassCleanup(cls.pool.close)
        with cls.pool.connection() as connection:
            database = connection.execute("SELECT current_database()").fetchone()[0]
            if not database.startswith("bookfinder_test_"):
                raise RuntimeError("禁止在非临时测试数据库清理数据")
