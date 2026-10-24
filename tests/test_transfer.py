import hashlib
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

from support_downloads import file_server

from bookfinder_shop.books.models import BookfinderError, ErrorCode, SourceHints
from bookfinder_shop.books.transfer import DownloadWorkspace, HTTPDownloader, ResolvedFile


class TransferTests(unittest.TestCase):
    def test_503_verification_page_is_actionable_and_not_retried_as_network(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            file_server(mode="verification") as (url, _, _),
        ):
            workspace = DownloadWorkspace(Path(directory), uuid4(), "test:1:pdf")
            with self.assertRaises(BookfinderError) as caught:
                self.downloader().download(ResolvedFile(url=url), workspace, workspace.load())
            self.assertEqual(caught.exception.error.code, ErrorCode.VERIFICATION_REQUIRED)
            self.assertFalse(caught.exception.error.retryable)

    def downloader(self):
        return HTTPDownloader(allow_local_http=True, checkpoint_bytes=65536)

    def test_interruption_and_strict_resume_across_new_client(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            file_server(mode="cut") as (url, calls, body),
        ):
            workspace = DownloadWorkspace(Path(directory), uuid4(), "test:1:pdf")
            resolved = ResolvedFile(url=url, hints=SourceHints(size_bytes=len(body), format="pdf"))
            with self.assertRaises(BookfinderError):
                self.downloader().download(resolved, workspace, workspace.load())
            recovered = workspace.load()
            self.assertEqual(recovered.confirmed_bytes, 262144)
            complete = self.downloader().download(resolved, workspace, recovered)
            self.assertTrue(complete.received_complete)
            self.assertEqual(workspace.partial.read_bytes(), body)
            self.assertEqual(calls[1], {"range": "bytes=262144-", "if_range": '"version-1"'})

    def test_ignored_range_restarts_instead_of_appending(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            file_server(mode="ignore_range") as (url, _, body),
        ):
            workspace = DownloadWorkspace(Path(directory), uuid4(), "test:1:pdf")
            resolved = ResolvedFile(url=url, hints=SourceHints(format="pdf", size_bytes=len(body)))
            with self.assertRaises(BookfinderError):
                self.downloader().download(resolved, workspace, workspace.load())
            self.downloader().download(resolved, workspace, workspace.load())
            self.assertEqual(workspace.partial.read_bytes(), body)

    def test_invalid_ranges_and_changed_versions_are_not_spliced(self):
        for mode in ("wrong_range", "changed", "416"):
            with (
                self.subTest(mode=mode),
                tempfile.TemporaryDirectory() as directory,
                file_server(mode=mode) as (url, _, body),
            ):
                workspace = DownloadWorkspace(Path(directory), uuid4(), "test:1:pdf")
                resolved = ResolvedFile(
                    url=url, hints=SourceHints(format="pdf", size_bytes=len(body))
                )
                with self.assertRaises(BookfinderError):
                    self.downloader().download(resolved, workspace, workspace.load())
                with self.assertRaises(BookfinderError) as caught:
                    self.downloader().download(resolved, workspace, workspace.load())
                self.assertEqual(caught.exception.error.code, ErrorCode.RANGE_MISMATCH)
                self.assertEqual(workspace.load().confirmed_bytes, 0)
                self.downloader().download(resolved, workspace, workspace.load())
                self.assertEqual(workspace.partial.read_bytes(), body)

    def test_missing_strong_validator_restarts(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            file_server(mode="no_etag") as (url, calls, body),
        ):
            workspace = DownloadWorkspace(Path(directory), uuid4(), "test:1:pdf")
            resolved = ResolvedFile(url=url, hints=SourceHints(format="pdf", size_bytes=len(body)))
            with self.assertRaises(BookfinderError):
                self.downloader().download(resolved, workspace, workspace.load())
            self.downloader().download(resolved, workspace, workspace.load())
            self.assertIsNone(calls[1]["range"])
            self.assertEqual(workspace.partial.read_bytes(), body)

    def test_unconfirmed_tail_discarded_and_corrupted_prefix_reset(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = DownloadWorkspace(Path(directory), uuid4(), "test:1:pdf")
            manifest = workspace.load()
            prefix = b"confirmed"
            workspace.partial.write_bytes(prefix + b"unconfirmed")
            workspace.save(
                manifest.model_copy(
                    update={
                        "confirmed_bytes": len(prefix),
                        "prefix_sha256": hashlib.sha256(prefix).hexdigest(),
                    }
                )
            )
            self.assertEqual(workspace.load().confirmed_bytes, len(prefix))
            self.assertEqual(workspace.partial.read_bytes(), prefix)
            workspace.partial.write_bytes(b"corrupted")
            self.assertEqual(workspace.load().confirmed_bytes, 0)

    def test_html_is_not_a_pdf_and_link_never_saved(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            file_server(body=b"<html>login</html>") as (url, _, _),
        ):
            workspace = DownloadWorkspace(Path(directory), uuid4(), "test:1:pdf")
            with self.assertRaises(BookfinderError) as caught:
                self.downloader().download(
                    ResolvedFile(url=url + "?token=secret", hints=SourceHints(format="pdf")),
                    workspace,
                    workspace.load(),
                )
            self.assertEqual(caught.exception.error.code, ErrorCode.INVALID_FILE)
            self.assertNotIn("token", workspace.manifest_path.read_text("utf-8"))

    def test_plain_http_is_disabled_outside_test_transport(self):
        with self.assertRaises(BookfinderError):
            HTTPDownloader()._valid_url("http://127.0.0.1/test")
