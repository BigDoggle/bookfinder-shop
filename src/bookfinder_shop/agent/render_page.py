"""隔离渲染 PDF 页面，限制 CPU、内存和输出尺寸，不记录 PDF 内容。"""

import math
import sys


def main():
    if sys.platform != "win32":
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (768 * 1024**2, 768 * 1024**2))
        resource.setrlimit(resource.RLIMIT_CPU, (15, 15))
        resource.setrlimit(resource.RLIMIT_FSIZE, (8 * 1024**2, 8 * 1024**2))
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    import pypdfium2 as pdfium

    if len(sys.argv) == 2:
        with pdfium.PdfDocument(sys.argv[1]) as doc:
            print(len(doc))
        return
    source, number, output = sys.argv[1:]
    number = int(number)
    if number < 1:
        raise ValueError("page out of range")
    with pdfium.PdfDocument(source) as doc:
        if number > len(doc):
            raise IndexError("page missing")
        page = doc[number - 1]
        try:
            width, height = page.get_size()
            if not all(math.isfinite(x) and x > 0 for x in (width, height)):
                raise ValueError("invalid page dimensions")
            bitmap = page.render(scale=min(2, 1600 / max(width, height)))
            try:
                image = bitmap.to_pil().convert("RGB")
                try:
                    image.save(output, "JPEG", quality=88)
                finally:
                    image.close()
            finally:
                bitmap.close()
        finally:
            page.close()


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        # 原始 PDF 解析错误可能包含内容或路径，不回显。
        print("PDF_RENDER_FAILED:" + type(exc).__name__, file=sys.stderr)
        raise SystemExit(2) from None
