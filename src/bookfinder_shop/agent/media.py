"""受控图片存储与 PDF 预览；数据库及检查点只保存引用，不保存 Base64。"""

import base64
import hashlib
import io
import json
import logging
import os
import subprocess
import sys
import tempfile
import warnings
from pathlib import Path
from uuid import UUID, uuid5

import portalocker
from PIL import Image, ImageOps
from psycopg.types.json import Jsonb

logger = logging.getLogger(__name__)
MAX_UPLOAD = 10 * 1024**2
MAX_PIXELS = 16_000_000
MAX_MODEL_IMAGES = 6
SAMPLE_PAGE_LIMIT = 12


class MediaError(ValueError):
    pass


class MediaStore:
    def __init__(self, root, repository):
        self.root, self.repo = Path(root).resolve() / "media", repository

    @staticmethod
    def normalize(data):
        if not data or len(data) > MAX_UPLOAD:
            raise MediaError("图片大小需在 1 字节至 10MB 之间")
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", Image.DecompressionBombWarning)
                with Image.open(io.BytesIO(data)) as source:
                    if source.format not in {"JPEG", "PNG", "WEBP", "GIF"}:
                        raise MediaError("仅支持 JPEG、PNG、WebP、GIF 图片")
                    if source.width * source.height > MAX_PIXELS:
                        raise MediaError("图片像素过大，请缩小后上传")
                    source.seek(0)
                    oriented = ImageOps.exif_transpose(source)
                    if "A" in oriented.getbands() or "transparency" in oriented.info:
                        rgba = oriented.convert("RGBA")
                        image = Image.new("RGB", rgba.size, "white")
                        image.paste(rgba, mask=rgba.getchannel("A"))
                        rgba.close()
                    else:
                        image = oriented.convert("RGB")
                    if oriented is not source:
                        oriented.close()
                    try:
                        image.thumbnail((1600, 1600))
                        output = io.BytesIO()
                        image.save(output, "JPEG", quality=88)
                        return output.getvalue(), image.width, image.height
                    finally:
                        image.close()
        except MediaError:
            raise
        except Exception as exc:
            logger.warning("图片无法读取 type=%s", type(exc).__name__)
            raise MediaError("图片无法读取，请换一张清晰图片") from None

    def path(self, digest):
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise MediaError("图片标识无效")
        return self.root / "images" / digest[:2] / (digest + ".jpg")

    def save(self, cid, data, *, kind="upload", binding=None):
        self.repo.conversation(cid)
        self.root.mkdir(parents=True, exist_ok=True)
        try:
            with portalocker.Lock(self.root / "normalize.lock", timeout=3):
                image, width, height = self.normalize(data)
        except portalocker.exceptions.LockException:
            raise MediaError("图片正在处理，请稍后再试") from None
        digest = hashlib.sha256(image).hexdigest()
        binding = binding or {}
        mid = uuid5(UUID(str(cid)), kind + ":" + digest + json.dumps(binding, sort_keys=True))
        # 单会话限额与写入在同一短事务内，防止并发上传绕过限额。
        with self.repo.pool.connection() as conn:
            conn.execute("SELECT id FROM agent.conversations WHERE id=%s FOR UPDATE", (cid,))
            count = conn.execute(
                "SELECT count(*) FROM agent.media WHERE conversation_id=%s", (cid,)
            ).fetchone()[0]
            existing = conn.execute("SELECT id FROM agent.media WHERE id=%s", (mid,)).fetchone()
            if count >= 100 and not existing:
                raise MediaError("本会话图片数量已达上限，请新建会话")
            self._publish_image(digest, image)
            conn.execute(
                "INSERT INTO agent.media(id,conversation_id,kind,sha256,width,height,"
                "size_bytes,binding) VALUES (%s,%s,%s,%s,%s,%s,%s,%s) "
                "ON CONFLICT(id) DO NOTHING",
                (mid, cid, kind, digest, width, height, len(image), Jsonb(binding)),
            )
        row = self.repo.query("SELECT * FROM agent.media WHERE id=%s", (mid,), one=True)
        logger.info("media.saved conversation_id=%s media_id=%s kind=%s", cid, mid, kind)
        return self.describe(row)

    def _publish_image(self, digest, image):
        path = self.path(digest)
        path.parent.mkdir(parents=True, exist_ok=True)
        # 内容寻址：并发只发布完整文件，不覆盖已有图片。
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
            temporary = Path(f.name)
            f.write(image)
            f.flush()
            os.fsync(f.fileno())
        try:
            try:
                os.link(temporary, path)
            except FileExistsError:
                if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
                    raise MediaError("缓存图片校验失败") from None
        finally:
            temporary.unlink(missing_ok=True)

    @staticmethod
    def describe(row):
        return {
            k: str(row[k]) if k == "id" else row[k]
            for k in ("id", "kind", "width", "height", "size_bytes", "binding")
        }

    def get(self, cid, mid):
        row = self.repo.query(
            "SELECT * FROM agent.media WHERE id=%s AND conversation_id=%s",
            (UUID(str(mid)), cid),
            one=True,
        )
        if not row:
            raise MediaError("图片不属于当前会话或已不可用")
        path = self.path(row["sha256"])
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != row["sha256"]:
            raise MediaError("图片文件缺失或损坏")
        return row, path

    def data_url(self, cid, mid):
        _, path = self.get(cid, mid)
        return "data:image/jpeg;base64," + base64.b64encode(path.read_bytes()).decode()

    def _run_pdfium(self, args):
        try:
            return subprocess.run(
                [sys.executable, "-m", "bookfinder_shop.agent.render_page", *args],
                capture_output=True,
                timeout=25,
                check=False,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        except (subprocess.TimeoutExpired, OSError):
            raise MediaError("页面渲染未完成，请稍后再试") from None

    def page_count(self, books, asset):
        if asset["format"] != "pdf" or asset["storage_status"] != "AVAILABLE":
            raise MediaError("仅能查看已下载完整且可读取的 PDF")
        self.root.mkdir(parents=True, exist_ok=True)
        with books.storage.open_asset(asset):
            try:
                with portalocker.Lock(self.root / "render.lock", timeout=3):
                    result = self._run_pdfium([str(books.storage.asset_path(asset["sha256"]))])
            except portalocker.exceptions.LockException:
                raise MediaError("页面渲染未完成，请稍后再试") from None
        text = result.stdout.decode().strip()
        if result.returncode or not text.isdigit() or int(text) < 1:
            raise MediaError("无法读取页数")
        return int(text)

    def viewed_pages(self, cid, file_id):
        rows = self.repo.query(
            "SELECT DISTINCT binding->>'page' AS page FROM agent.media "
            "WHERE conversation_id=%s AND kind='pdf_page' AND binding->>'file_id'=%s",
            (cid, str(file_id)),
        )
        return {int(row["page"]) for row in rows if str(row["page"]).isdigit()}

    def pdf_pages(self, cid, books, asset, pages, binding):
        if asset["format"] != "pdf" or asset["storage_status"] != "AVAILABLE":
            raise MediaError("仅能查看已下载完整且可读取的 PDF")
        total = self.page_count(books, asset)
        if (
            not pages
            or len(pages) > 3
            or len(set(pages)) != len(pages)
            or any(type(n) is not int or not 1 <= n <= total for n in pages)
        ):
            raise MediaError("每次查看 1～3 页，页码须在本书范围内")
        # 同一文件的抽查有页数上限，避免把整本逐页读完。
        already = self.viewed_pages(cid, asset["id"])
        if len(already | set(pages)) > SAMPLE_PAGE_LIMIT:
            raise MediaError(f"这次抽查最多查看 {SAMPLE_PAGE_LIMIT} 个不同页")
        results = []
        # PENDING 文件可供版本确认；此处不改变正文验收结论。
        with books.storage.open_asset(asset):
            for page in pages:
                cache = self.root / "pages" / (asset["sha256"] + f"-v1-{page}.jpg")
                cache.parent.mkdir(parents=True, exist_ok=True)
                with portalocker.Lock(str(cache) + ".lock", timeout=2):
                    if not cache.exists():
                        with tempfile.TemporaryDirectory(dir=cache.parent) as tmp:
                            output = Path(tmp) / "page.jpg"
                            try:
                                with portalocker.Lock(self.root / "render.lock", timeout=3):
                                    result = self._run_pdfium(
                                        [
                                            str(books.storage.asset_path(asset["sha256"])),
                                            str(page),
                                            str(output),
                                        ]
                                    )
                            except portalocker.exceptions.LockException:
                                raise MediaError("页面渲染未完成，请稍后再试") from None
                            if result.returncode or not output.exists():
                                raise MediaError("该页无法渲染或页码不存在，请检查其他页面")
                            output.replace(cache)
                image = self.save(
                    cid,
                    cache.read_bytes(),
                    kind="pdf_page",
                    binding={
                        **binding,
                        "file_id": str(asset["id"]),
                        "page": page,
                    },
                )
                results.append(image)
        return results
