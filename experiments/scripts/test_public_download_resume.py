"""用合成 PDF 核对续传契约，防止把整页或错误范围追加到部分文件。"""
import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from pypdf import PdfWriter
import download_public_book as download


class ResumeTests(unittest.TestCase):
    def exercise(self, status, range_start=None, truncate=False):
        writer = PdfWriter()
        writer.add_blank_page(width=100, height=100)
        writer.add_blank_page(width=100, height=100)
        buffer = io.BytesIO()
        writer.write(buffer)
        data = buffer.getvalue()
        offset = 160
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            partial = root / 'var/tmp/pdfs/control.pdf.partial'
            partial.parent.mkdir(parents=True)
            partial.write_bytes(data[:offset])
            link = root / 'link.json'
            link.write_text('{"url":"https://example.invalid/control.pdf"}')
            record = root / 'report.json'
            output = root / 'output/control.pdf'
            start = offset if range_start is None else range_start
            body = data[offset:-20] if truncate else data[offset:]

            class Response:
                status_code = status
                url = 'https://example.invalid/control.pdf'
                headers = {'Content-Range': f'bytes {start}-{len(data)-1}/{len(data)}',
                           'content-length': str(len(data)-offset), 'content-type': 'application/pdf'}
                def __enter__(self): return self
                def __exit__(self, *args): return False
                def iter_content(self, size): yield body

            args = ['download', '--link-file', str(link), '--output', str(output),
                    '--record', str(record), '--expected-bytes', str(len(data)), '--resume', '--source', 'offline-control']
            with patch.object(download, 'ROOT', root), patch.object(sys, 'argv', args), \
                 patch.object(download.requests, 'get', return_value=Response()) as get, contextlib.redirect_stdout(io.StringIO()):
                download.main()
            result = json.loads(record.read_text(encoding='utf-8'))
            self.assertEqual(get.call_args.kwargs['headers']['Range'], f'bytes={offset}-')
            if status != 206 or start != offset:
                self.assertEqual(partial.read_bytes(), data[:offset])
            if output.exists(): self.assertEqual(output.read_bytes(), data)
            return result

    def test_valid_206(self):
        self.assertTrue(self.exercise(206)['http_file_complete'])

    def test_200_never_appended(self):
        self.assertEqual(self.exercise(200)['error'], 'range_not_honored')

    def test_wrong_offset_never_appended(self):
        self.assertEqual(self.exercise(206, 0)['error'], 'range_not_honored')

    def test_truncation_rejected(self):
        self.assertFalse(self.exercise(206, truncate=True)['http_file_complete'])


if __name__ == '__main__': unittest.main()
