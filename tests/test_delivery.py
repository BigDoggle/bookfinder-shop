"""CLI 协议及真实 PostgreSQL 发布流程测试；默认不访问百度网盘。"""

import io
import json
import os
import subprocess
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from psycopg.types.json import Jsonb
from pypdf import PdfWriter
from test_repository import PostgresTestCase

from bookfinder_shop.books.baidupcs import BaiduPCSClient
from bookfinder_shop.books.bdpan import BdpanClient, DeliveryError
from bookfinder_shop.books.delivery import DeliveryService, book_filename
from bookfinder_shop.books.delivery_repository import DeliveryRepository
from bookfinder_shop.books.storage import FileStore


class ClientTests(unittest.TestCase):
    def client(self, response=None, returncode=0):
        runner = Mock(
            return_value=SimpleNamespace(
                stdout=json.dumps(response).encode(),
                stderr=b"private-secret",
                returncode=returncode,
            )
        )
        with patch("bookfinder_shop.books.bdpan.shutil.which", return_value="bdpan"):
            return BdpanClient("bdpan", runner=runner), runner

    def test_zero_exit_business_error_is_failure_and_not_leaked(self):
        client, runner = self.client({"code": 1, "error": "private-secret"})
        with self.assertRaises(DeliveryError) as error:
            client.ensure_login()
        self.assertEqual(error.exception.code, "CLI_REJECTED")
        self.assertNotIn("private-secret", str(error.exception))
        self.assertEqual(runner.call_count, 1)

    def test_missing_target_is_distinguished_from_access_denied(self):
        client, _ = self.client({"code": 1, "error": "找不到指定文件（错误码 -9）"})
        self.assertIsNone(client.stat("a" * 64 + ".pdf"))
        client, _ = self.client({"code": 1, "error": "权限不足"})
        with self.assertRaises(DeliveryError):
            client.stat("a" * 64 + ".pdf")

    def test_timeout_retries_only_read_operations(self):
        client, runner = self.client()
        runner.side_effect = subprocess.TimeoutExpired("private-secret", 1)
        with self.assertRaises(DeliveryError):
            client.ensure_login()
        self.assertEqual(runner.call_count, 2)
        runner.reset_mock()
        with self.assertRaises(DeliveryError):
            client.share("a" * 64 + ".pdf", 7)
        self.assertEqual(runner.call_count, 1)

    def test_requires_login_and_never_automatically_logs_in(self):
        client, runner = self.client({"authenticated": False, "has_valid_token": False})
        with self.assertRaises(DeliveryError) as error:
            client.ensure_login()
        self.assertEqual(error.exception.code, "AUTH_REQUIRED")
        self.assertEqual(runner.call_args.args[0][1], "whoami")

    def test_upstream_numeric_error_is_safe_and_actionable(self):
        client, _ = self.client({"code": 1, "error": "private-secret 错误码 13998"})
        with self.assertRaises(DeliveryError) as error:
            client.share("a" * 64 + ".pdf", 7)
        self.assertEqual(error.exception.public()["upstream_code"], 13998)
        self.assertEqual(error.exception.code, "APP_NOT_ALLOWED")
        self.assertNotIn("private-secret", str(error.exception))

    def test_remote_path_and_share_url_are_validated(self):
        client, runner = self.client({"link": "https://evil.example/file", "period": 7})
        with self.assertRaises(DeliveryError):
            client.stat("../outside.pdf")
        runner.assert_not_called()
        with self.assertRaises(DeliveryError):
            client.share("a" * 64 + ".pdf", 7)

    def test_json_and_exit_code_both_checked(self):
        client, runner = self.client({"code": 0}, returncode=1)
        with self.assertRaises(DeliveryError):
            client.ensure_login()
        runner.return_value.returncode = 0
        runner.return_value.stdout = b"<html>private-secret</html>"
        with self.assertRaises(DeliveryError) as error:
            client.ensure_login()
        self.assertEqual(error.exception.code, "INVALID_RESPONSE")

    def test_command_never_uses_shell_or_cli_config_override(self):
        client, runner = self.client({"authenticated": True, "has_valid_token": True})
        client.ensure_login()
        argv = runner.call_args.args[0]
        self.assertNotIn("--config-path", argv)
        self.assertNotIn("shell", runner.call_args.kwargs)
        self.assertEqual(runner.call_args.kwargs["stdin"], subprocess.DEVNULL)
        for key in ("--agentname", "--session-id", "--session-input", "--no-check-update"):
            self.assertIn(key, argv)

    def test_default_backend_uses_official_tool_and_named_directory(self):
        with patch.dict(os.environ, {"BOOKFINDER_BDPAN_ENABLED": "1"}, clear=True):
            with patch("bookfinder_shop.books.bdpan.shutil.which", return_value="bdpan"):
                client = BdpanClient.from_env()
        self.assertEqual(type(client), BdpanClient)
        self.assertEqual(client.directory, "找书商铺")
        self.assertEqual(client.publication_scope, "bdpan:找书商铺")

    def test_official_subdirectory_is_applied_to_all_file_operations(self):
        client, runner = self.client([{"path": "/apps/bdpan/找书商铺/书名.pdf"}])
        client.directory = "找书商铺"
        client.stat("书名.pdf")
        self.assertEqual(runner.call_args.args[0][2], "找书商铺/书名.pdf")
        client.upload(Path("book.pdf"), "书名.pdf")
        self.assertIn("找书商铺/书名.pdf", runner.call_args.args[0])
        with tempfile.TemporaryDirectory() as tmp:
            client.download("书名.pdf", Path(tmp) / "book.pdf")
        self.assertEqual(runner.call_args.args[0][2], "找书商铺/书名.pdf")
        runner.return_value.stdout = json.dumps(
            {"link": "https://pan.baidu.com/s/test", "period": 7}
        ).encode()
        client.share("书名.pdf", 7)
        self.assertEqual(runner.call_args.args[0][2], "找书商铺/书名.pdf")

    def test_official_directory_cannot_escape_application_scope(self):
        for directory in ("../其他", "/王大猪", "..", "-bad", "目录\n", "a/b"):
            with self.subTest(directory=directory), self.assertRaises(DeliveryError):
                BdpanClient("bdpan", directory=directory)

    def test_official_directory_is_created_and_verified_before_publish(self):
        client, runner = self.client()
        client.directory = "找书商铺"
        runner.side_effect = [
            SimpleNamespace(stdout=json.dumps(value).encode(), returncode=0)
            for value in (
                {"authenticated": True, "has_valid_token": True},
                {"code": 1, "error": "错误码 -9"},
                {"code": 0},
                [{"path": "/apps/bdpan/找书商铺", "isdir": 1}],
            )
        ]
        client.ensure_login()
        self.assertEqual(
            [call.args[0][1] for call in runner.call_args_list], ["whoami", "ls", "mkdir", "ls"]
        )

    def test_directory_contents_and_empty_directory_are_valid_but_other_scope_is_not(self):
        for rows, valid in (
            ([], True),
            ([{"path": "/apps/bdpan/找书商铺/书名.pdf"}], True),
            ([{"path": "/apps/bdpan/其他/书名.pdf"}], False),
            ([None], False),
        ):
            with self.subTest(rows=rows):
                client, runner = self.client()
                client.directory = "找书商铺"
                runner.side_effect = [
                    SimpleNamespace(stdout=json.dumps(value).encode(), returncode=0)
                    for value in ({"authenticated": True, "has_valid_token": True}, rows)
                ]
                if valid:
                    client.ensure_login()
                else:
                    with self.assertRaises(DeliveryError):
                        client.ensure_login()


class FilenameTests(unittest.TestCase):
    def test_book_name_edition_and_volume(self):
        asset = {
            "book_metadata": {"title": "化工原理", "edition": "第四版", "volumes": ["上册"]},
            "format": "pdf",
        }
        self.assertEqual(book_filename(asset), "化工原理（第四版，上册）.pdf")

    def test_details_already_in_title_are_not_repeated(self):
        asset = {
            "book_metadata": {"title": "国际组织（第二版）.pdf", "edition": "第二版"},
            "format": "pdf",
        }
        self.assertEqual(book_filename(asset), "国际组织（第二版）.pdf")

    def test_unsafe_title_is_sanitized_and_bounded(self):
        for title in ("../../书名/第一章", "--config-path", "题名\x00\n名称", "书" * 1000):
            name = book_filename({"book_metadata": {"title": title}, "format": "pdf"})
            self.assertEqual(BdpanClient._path(name), name)
            self.assertLessEqual(len(name.encode("utf-8")), 220)

    def test_missing_title_does_not_fall_back_to_hash(self):
        with self.assertRaises(DeliveryError) as error:
            book_filename({"book_metadata": {}, "format": "pdf"})
        self.assertEqual(error.exception.code, "BOOK_TITLE_REQUIRED")

    def test_renaming_does_not_allow_root_path_or_option_injection(self):
        for path in ("/王大猪/test.pdf", "../test.pdf", "--help.pdf", "书\u202e.pdf"):
            with self.assertRaises(DeliveryError):
                BdpanClient._path(path)


class RootClientTests(unittest.TestCase):
    def client(self, text):
        runner = Mock(
            return_value=SimpleNamespace(
                stdout=text.encode("utf-8"), stderr=b"private-cookie", returncode=0
            )
        )
        with patch("bookfinder_shop.books.bdpan.shutil.which", return_value="pcs"):
            return BaiduPCSClient("pcs", Path("private-test-profile"), runner=runner), runner

    def test_root_metadata_is_exact_and_error_zero_exit_is_not_success(self):
        text = """[0] --------
  类型 文件
  文件路径 /王大猪/找书商铺/化工原理（第四版，上册）.pdf
  文件名称 化工原理（第四版，上册）.pdf
  文件大小 780, 780B
  fs_id 123
  修改日期 2026-10-26 12:00:00
"""
        client, runner = self.client(text)
        meta = client.stat("化工原理（第四版，上册）.pdf")
        self.assertEqual(meta["size"], 780)
        self.assertEqual(meta["fsid"], "123")
        self.assertEqual(runner.call_args.kwargs["env"]["BAIDUPCS_GO_VERBOSE"], "0")
        runner.return_value.stdout = text.replace("/王大猪", "/其他目录").encode()
        with self.assertRaises(DeliveryError):
            client.stat("化工原理（第四版，上册）.pdf")

    def test_missing_root_file_and_expired_auth_are_not_confused(self):
        client, runner = self.client("获取元信息: 代码: 31066, 消息: 文件或目录不存在")
        self.assertIsNone(client.stat("测试.pdf"))
        runner.return_value.stdout = "获取元信息: 代码: 31045, 消息: 用户未登录".encode()
        with self.assertRaises(DeliveryError) as error:
            client.stat("测试.pdf")
        self.assertEqual(error.exception.upstream_code, 31045)

    def test_share_receives_only_scoped_path_and_checks_actual_result(self):
        client, runner = self.client(
            "shareID: 123, 链接: https://pan.baidu.com/s/testOnly, 密码: abcd"
        )
        result = client.share("测试.pdf", 7)
        self.assertEqual(result, {"link": "https://pan.baidu.com/s/testOnly", "pwd": "abcd"})
        argv = runner.call_args.args[0]
        self.assertEqual(argv[-1], "/王大猪/找书商铺/测试.pdf")
        runner.return_value.stdout = "分享失败: 代码: 31045, 消息: 用户未登录".encode()
        with self.assertRaises(DeliveryError):
            client.share("测试.pdf", 7)

    def test_directory_scope_rejects_globs_traversal_and_account_root(self):
        for directory in ("/", "/王大猪/../其他", "/王大猪/*", "/王大猪/[ab]"):
            with patch("bookfinder_shop.books.bdpan.shutil.which", return_value="pcs"):
                with self.assertRaises(DeliveryError):
                    BaiduPCSClient("pcs", Path("private-test-profile"), directory=directory)

    def test_login_checks_selected_directory_without_list_account_contents(self):
        client, runner = self.client("")
        runner.side_effect = [
            SimpleNamespace(stdout="当前帐号 uid: 123, 用户名: 测试".encode(), returncode=0),
            SimpleNamespace(stdout="类型 目录\n目录路径 /王大猪/找书商铺\n".encode(), returncode=0),
        ]
        client.ensure_login()
        self.assertEqual([call.args[0][1] for call in runner.call_args_list], ["who", "meta"])


class FakeBdpan:
    def __init__(self):
        self.content = None
        self.uploads, self.shares, self.downloads = 0, 0, 0
        self.fail_share = False
        self.fail_upload_after_write = False
        self.entered, self.proceed = None, None

    def ensure_login(self):
        pass

    def stat(self, remote):
        return (
            None
            if self.content is None
            else {
                "fsid": "123",
                "size": len(self.content),
                "server_mtime": "unchanged",
                "isdir": False,
            }
        )

    def upload(self, local, remote):
        self.uploads += 1
        self.last_upload_name = remote
        self.content = local.read_bytes()
        if self.fail_upload_after_write:
            self.fail_upload_after_write = False
            raise DeliveryError("CLI_TIMEOUT", "上传结果未知")

    def download(self, remote, local):
        self.downloads += 1
        local.write_bytes(self.content)

    def share(self, remote, period):
        self.shares += 1
        if self.entered:
            self.entered.set()
            if not self.proceed.wait(5):
                raise TimeoutError()
        if self.fail_share:
            raise DeliveryError("CLI_TIMEOUT", "分享结果未知")
        return {"link": "https://pan.baidu.com/s/testOnly", "pwd": "abcd"}


class DeliveryTests(PostgresTestCase):
    def setUp(self):
        super().setUp()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = FileStore(Path(self.temp.name))
        self.file_id = uuid4()
        document = PdfWriter()
        document.add_blank_page(width=100, height=100)
        buffer = io.BytesIO()
        document.write(buffer)
        data = buffer.getvalue()
        import hashlib

        digest = hashlib.sha256(data).hexdigest()
        path = self.store.asset_path(digest)
        path.parent.mkdir(parents=True)
        path.write_bytes(data)
        with self.pool.connection() as conn:
            conn.execute(
                """INSERT INTO bookfinder.file_assets
                (id,sha256,size_bytes,format,storage_status,book_metadata,review_status,
                 review,source_provenance)
                 VALUES (%s,%s,%s,'pdf','AVAILABLE',%s,'ACCEPTED',%s,%s)""",
                (self.file_id, digest, len(data), Jsonb({"title": "测试"}), Jsonb({}), Jsonb({})),
            )
        self.repo = DeliveryRepository(self.pool)
        self.client = FakeBdpan()
        self.books = SimpleNamespace(repository=self.repository, storage=self.store)
        self.service = DeliveryService(self.books, self.repo, self.client)

    def test_upload_share_and_duplicate_reuse(self):
        first = self.service.create_share(self.file_id)
        second = self.service.create_share(self.file_id)
        self.assertFalse(first["customer_delivered"])
        self.assertTrue(second["reused"])
        self.assertEqual((self.client.uploads, self.client.shares), (1, 1))
        self.assertEqual(first["share_url"], second["share_url"])
        self.assertEqual(self.client.last_upload_name, "测试.pdf")

    def test_updated_metadata_does_not_lose_registered_remote_path(self):
        self.service.create_share(self.file_id)
        with self.pool.connection() as conn:
            conn.execute(
                "UPDATE bookfinder.file_assets SET book_metadata=%s",
                (Jsonb({"title": "新的书目名称"}),),
            )
        second = self.service.create_share(self.file_id)
        self.assertTrue(second["reused"])
        self.assertEqual(self.repo.get(self.file_id)["remote_identity"]["path"], "测试.pdf")
        self.assertEqual(self.client.uploads, 1)

    def test_backend_change_does_not_reuse_another_directory_share(self):
        self.service.create_share(self.file_id)
        self.client.publication_scope = "baidupcs:/王大猪/找书商铺"
        result = self.service.create_share(self.file_id)
        self.assertFalse(result["reused"])
        self.assertEqual(self.client.shares, 2)
        self.assertEqual(
            self.repo.get(self.file_id)["remote_identity"]["backend"], self.client.publication_scope
        )

    def test_expired_share_renews_without_upload(self):
        self.service.create_share(self.file_id)
        with self.pool.connection() as conn:
            conn.execute(
                "UPDATE bookfinder.file_publications SET share_expires_at=%s",
                (datetime.now(UTC) - timedelta(seconds=1),),
            )
        self.service.create_share(self.file_id)
        self.assertEqual((self.client.uploads, self.client.shares), (1, 2))

    def test_crash_after_upload_recovers_by_hash_without_overwrite(self):
        self.client.fail_upload_after_write = True
        with self.assertRaises(DeliveryError):
            self.service.create_share(self.file_id)
        self.assertIsNone(self.repo.get(self.file_id))
        self.service.create_share(self.file_id)
        self.assertEqual(self.client.uploads, 1)
        self.assertEqual(self.client.downloads, 1)

    def test_remote_conflict_is_not_overwritten(self):
        self.client.content = b"other content"
        with self.assertRaises(DeliveryError) as error:
            self.service.create_share(self.file_id)
        self.assertEqual(error.exception.code, "REMOTE_CONFLICT")
        self.assertEqual((self.client.uploads, self.client.shares), (0, 0))

    def test_unknown_share_blocks_retry_even_if_remote_missing(self):
        self.client.fail_share = True
        with self.assertRaises(DeliveryError):
            self.service.create_share(self.file_id)
        self.assertEqual(self.repo.get(self.file_id)["share_state"], "UNKNOWN")
        self.client.content = None
        with self.assertRaises(DeliveryError) as error:
            self.service.create_share(self.file_id)
        self.assertEqual(error.exception.code, "SHARE_UNCERTAIN")
        self.assertEqual(self.client.shares, 1)
        self.service.reset_share(self.file_id)
        self.assertEqual(self.repo.get(self.file_id)["share_state"], "NONE")

    def test_crash_after_begin_share_is_uncertain(self):
        self.service.create_share(self.file_id)
        self.repo.begin_share(self.file_id, 7)
        with self.assertRaises(DeliveryError) as error:
            self.service.create_share(self.file_id, period=1)
        self.assertEqual(error.exception.code, "SHARE_UNCERTAIN")
        self.assertEqual(self.client.shares, 1)

    def test_admin_reset_of_revoked_ready_share_does_not_reupload(self):
        self.service.create_share(self.file_id)
        self.service.reset_share(self.file_id)
        self.service.create_share(self.file_id)
        self.assertEqual((self.client.uploads, self.client.shares), (1, 2))

    def test_lost_database_ack_after_commit_reuses_saved_share(self):
        original = self.repo.complete_share

        def lost_ack(*args):
            original(*args)
            raise ConnectionError("simulated lost commit acknowledgement")

        with patch.object(self.repo, "complete_share", side_effect=lost_ack):
            with self.assertRaises(ConnectionError):
                self.service.create_share(self.file_id)
        self.assertEqual(self.repo.get(self.file_id)["share_state"], "READY")
        self.assertTrue(self.service.create_share(self.file_id)["reused"])
        self.assertEqual(self.client.shares, 1)

    def test_invalid_or_rejected_asset_never_uploaded(self):
        for period in (0, 2, True):
            with self.assertRaises(DeliveryError):
                self.service.create_share(self.file_id, period=period)
        with self.pool.connection() as conn:
            conn.execute("UPDATE bookfinder.file_assets SET review_status='REJECTED'")
        with self.assertRaises(DeliveryError):
            self.service.create_share(self.file_id)
        self.assertEqual(self.client.uploads, 0)

    def test_concurrent_calls_cannot_duplicate_upload_or_share(self):
        self.client.entered, self.client.proceed = threading.Event(), threading.Event()
        with ThreadPoolExecutor(2) as executor:
            first = executor.submit(self.service.create_share, self.file_id)
            self.assertTrue(self.client.entered.wait(3))
            with self.assertRaises(DeliveryError) as error:
                self.service.create_share(self.file_id)
            self.assertEqual(error.exception.code, "BUSY")
            self.client.proceed.set()
            first.result(timeout=5)
        self.assertTrue(self.service.create_share(self.file_id)["reused"])
        self.assertEqual((self.client.uploads, self.client.shares), (1, 1))

    def test_cli_secrets_and_share_code_are_not_logged(self):
        with self.assertLogs("bookfinder_shop.books", level="INFO") as captured:
            self.service.create_share(self.file_id)
        logs = "\n".join(captured.output)
        self.assertNotIn("abcd", logs)
        self.assertNotIn("pan.baidu.com", logs)
        self.assertIn("delivery.share_created", logs)

    @unittest.skipUnless(os.getenv("BOOKFINDER_LIVE_BDPAN") == "1", "需显式启用网盘实测")
    def test_live_official_cli_with_self_generated_pdf(self):
        client = BdpanClient.from_env()
        self.assertIsNotNone(client)
        with self.pool.connection() as conn:
            conn.execute(
                "UPDATE bookfinder.file_assets SET book_metadata=%s",
                (Jsonb({"title": "网盘文件名验证（自制测试PDF）"}),),
            )
        service = DeliveryService(self.books, self.repo, client)
        first = service.create_share(self.file_id)
        second = service.create_share(self.file_id)
        self.assertTrue(second["reused"])
        self.assertEqual(first["share_url"], second["share_url"])
        asset = self.repository.get_asset(self.file_id)
        target = Path(self.temp.name) / "live-back.pdf"
        remote = self.repo.get(self.file_id)["remote_identity"]["path"]
        client.download(remote, target)
        self.assertEqual(service._hash(target), asset["sha256"])
        # 只保存脱敏结论，测试数据库销毁前不输出分享链接或任何账号身份。
        proof = {
            "checked_at": datetime.now(UTC).isoformat(),
            "self_generated_pdf": True,
            "official_cli": not isinstance(client, BaiduPCSClient),
            "backend": getattr(client, "publication_scope", "bdpan"),
            "remote_directory": getattr(client, "directory", "/apps/bdpan"),
            "share_created": True,
            "share_reused": True,
            "download_hash_matches": True,
            "sha256": asset["sha256"],
            "customer_delivered": False,
            "readable_filename": remote,
        }
        record = (
            "service-validation-root.json"
            if isinstance(client, BaiduPCSClient)
            else ("service-validation.json")
        )
        evidence = Path("var/runs/baidu-netdisk") / record
        evidence.parent.mkdir(parents=True, exist_ok=True)
        evidence.write_text(json.dumps(proof, indent=2) + "\n", encoding="utf-8")
