"""核验公开文件链接的实际传输；有总时长上限，不使用任何站点账号或浏览器 Cookie。"""
import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import time
from urllib.parse import urlsplit

import requests
from local_account_download import verify_pdf, ProbeError

ROOT = Path(__file__).resolve().parents[2]


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--link-file", type=Path, required=True)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--record", type=Path, required=True)
    p.add_argument("--expected-bytes", type=int)
    p.add_argument("--expected-md5")
    p.add_argument("--max-seconds", type=int, default=600)
    p.add_argument("--resume", action="store_true", help="仅在服务器实际返回正确 206 范围时续传本机部分文件")
    p.add_argument("--source", required=True)
    a = p.parse_args()
    link = json.loads(a.link_file.read_text(encoding="utf-8"))["url"]
    if urlsplit(link).scheme != "https":
        raise ValueError("only_https_file_links")
    report = {"source":a.source,"checked_at":datetime.now(timezone.utc).isoformat(),
        "file_host":urlsplit(link).hostname,"http_file_complete":False,"book_complete":None,"received_bytes":0,
        "expected_bytes":a.expected_bytes,"expected_md5":a.expected_md5}
    temporary = ROOT / "var/tmp/pdfs" / (a.output.name + ".partial")
    temporary.parent.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()

    def save():
        report["elapsed_seconds"] = round(time.monotonic()-started,2)
        a.record.parent.mkdir(parents=True, exist_ok=True)
        a.record.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding="utf-8")

    try:
        if a.output.exists():
            raise ProbeError("destination_exists","成果已存在，未覆盖")
        offset=temporary.stat().st_size if a.resume and temporary.exists() else 0
        if a.resume and not offset:
            raise ProbeError("missing_resume_file","没有可续传的部分文件")
        if temporary.exists() and not a.resume:
            raise ProbeError("partial_already_exists","已有部分文件；需明确续传，避免覆盖")
        headers={"Accept-Encoding":"identity"}
        if offset:
            with temporary.open("rb") as prefix:
                if not prefix.read(1024).lstrip().startswith(b"%PDF-"):
                    raise ProbeError("invalid_resume_prefix","已有部分文件不是 PDF")
            headers["Range"]=f"bytes={offset}-"
        report.update(resume_offset=offset,received_bytes=offset)
        with requests.get(link,stream=True,timeout=(15,30),headers=headers) as response:
            report.update(http_status=response.status_code,content_type=response.headers.get("content-type"),
                file_host=urlsplit(response.url).hostname,declared_length=response.headers.get("content-length"))
            # 仅保留安全的诊断字段，不记录 Cookie、Location 或签名链接。
            report["transfer_headers"]={k:response.headers[k] for k in ("Server","Accept-Ranges","X-Accel-Limit-Rate","Retry-After") if k in response.headers}
            save()
            if offset:
                match=re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)",response.headers.get("Content-Range", ""))
                if response.status_code!=206 or not match or int(match[1])!=offset:
                    raise ProbeError("range_not_honored","服务器未按指定起点续传，保留现有文件")
                if a.expected_bytes and (int(match[3])!=a.expected_bytes or int(match[2])!=a.expected_bytes-1):
                    raise ProbeError("range_total_mismatch","续传总长度或终点与目标不符")
                report["content_range"]=response.headers["Content-Range"]
            elif response.status_code != 200:
                raise ProbeError(f"file_http_{response.status_code}","文件响应未成功")
            sha,md5 = hashlib.sha256(),hashlib.md5()
            if offset:
                with temporary.open("rb") as prefix:
                    for block in iter(lambda:prefix.read(1048576),b""):
                        sha.update(block)
                        md5.update(block)
            checkpoint=offset
            with temporary.open("ab" if offset else "wb") as out:
                for chunk in response.iter_content(65536):
                    if time.monotonic()-started > a.max_seconds:
                        raise ProbeError("total_time_budget_exceeded","本次传输超出总时长上限")
                    if not chunk:continue
                    if report["received_bytes"]==0 and not chunk[:1024].lstrip().startswith(b"%PDF-"):
                        raise ProbeError("not_pdf","响应不是 PDF")
                    out.write(chunk)
                    sha.update(chunk)
                    md5.update(chunk)
                    report["received_bytes"]+=len(chunk)
                    if report["received_bytes"]>250*1024*1024:
                        raise ProbeError("size_limit","文件超过上限")
                    if report["received_bytes"]>=checkpoint:
                        checkpoint=report["received_bytes"]+5*1024*1024
                        save()
                        print(json.dumps({"source":a.source,"received_bytes":report["received_bytes"],"elapsed_seconds":report["elapsed_seconds"]},ensure_ascii=False),flush=True)
            size=report["received_bytes"]
            declared=report["declared_length"]
            declared=int(declared) if declared and declared.isdigit() and not response.headers.get("content-encoding") else None
            if offset and declared is not None:
                declared+=offset
            result=verify_pdf(temporary,size,declared,a.expected_bytes)
            if a.expected_md5 and md5.hexdigest()!=a.expected_md5:
                raise ProbeError("md5_mismatch","文件与目标标识不符")
            a.output.parent.mkdir(parents=True,exist_ok=True)
            temporary.replace(a.output)
            report.update(result,bytes=size,sha256=sha.hexdigest(),md5=md5.hexdigest(),local_path=str(a.output.resolve()))
    except Exception as exc:
        report["error"]=getattr(exc,"code",type(exc).__name__)
    finally:
        report["partial_retained"]=temporary.exists()
        if temporary.exists():report["partial_path"]=str(temporary.resolve())
        save()
    print(json.dumps(report,ensure_ascii=False,indent=2),flush=True)


if __name__=="__main__":
    main()
