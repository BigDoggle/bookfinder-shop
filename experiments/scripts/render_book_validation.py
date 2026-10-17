"""渲染本地教材核验页；正文不写入 JSON，仅记录匹配信号与预览路径。"""

import argparse
import json
from pathlib import Path

from pypdf import PdfReader
import pypdfium2 as pdfium


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pdf", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--isbn", required=True)
    parser.add_argument("--title", default="化工原理", help="要核对的书名")
    parser.add_argument("--edition", default="第四版", help="要核对的版次文字")
    parser.add_argument("--extra-pages", type=int, nargs="*", default=[], help="额外核验的页码，从 1 开始")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    reader = PdfReader(args.pdf)
    count = len(reader.pages)
    # 封面、版权/前言、目录附近和末页供人工核验；不自动宣布整书内容完整。
    indices = sorted({i for i in (0, 1, 2, 3, 5, 6, count - 1,
                                 *(page - 1 for page in args.extra_pages)) if 0 <= i < count})
    sample_text = "\n".join(reader.pages[i].extract_text() or "" for i in range(min(12, count)))
    compact = "".join(c for c in sample_text if c.isdigit())
    result = {"file": str(args.pdf.resolve()), "pages": count,
              "sample_text_characters": len(sample_text.strip()),
              "expected_title": args.title, "expected_edition": args.edition,
              "text_signals": {"title": (args.title in sample_text) if sample_text.strip() else None,
                               "edition": (args.edition in sample_text) if sample_text.strip() else None,
                               "isbn_digits": (args.isbn in compact) if sample_text.strip() else None}, "previews": []}
    reader.close()
    document = pdfium.PdfDocument(str(args.pdf))
    try:
        for index in indices:
            page = document[index]
            bitmap = page.render(scale=1.35)
            image = bitmap.to_pil()
            path = args.output / f"page-{index + 1:04d}.png"
            image.save(path)
            result["previews"].append({"page": index + 1, "path": str(path.resolve())})
            image.close()
            bitmap.close()
            page.close()
    finally:
        document.close()
    (args.output / "review.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
