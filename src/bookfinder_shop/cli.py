"""本地开发入口；凭据只从环境或本机加密配置读取。"""

import argparse
import asyncio
from pathlib import Path

from .books.models import BookfinderError, SearchQuery
from .books.sources import search_service


def main() -> int:
    parser = argparse.ArgumentParser(description="找书模块开发入口")
    commands = parser.add_subparsers(dest="command", required=True)
    source_options = argparse.ArgumentParser(add_help=False)
    source_options.add_argument("--zlibrary-login-file", type=Path)
    source_options.add_argument("--mcp-executable", type=Path)
    source_options.add_argument("--work-directory", type=Path, default=Path("var/tmp/mcp-search"))
    search = commands.add_parser("search", parents=[source_options], help="检索书源")
    search.add_argument("title", nargs="?")
    for field in ("isbn", "author", "edition"):
        search.add_argument("--" + field)
    search.add_argument("--format", choices=("pdf", "epub"))
    search.add_argument("--limit", type=int, default=25)
    args = parser.parse_args()
    try:
        if args.command == "search":
            query = SearchQuery(
                title=args.title,
                authors=(args.author,) if args.author else (),
                isbns=(args.isbn,) if args.isbn else (),
                edition=args.edition,
                format=args.format,
                limit=args.limit,
            )
            result = asyncio.run(
                search_service(
                    login_file=args.zlibrary_login_file,
                    executable=args.mcp_executable,
                    work_directory=args.work_directory,
                ).search_books(query)
            )
            print(result.model_dump_json(indent=2))
            return 0
    except (ValueError, BookfinderError) as exc:
        parser.exit(2, f"{exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
