"""只上传自制测试 PDF，不读取或覆盖账号内已有文件。"""

import argparse
import hashlib
import io
import json
import logging
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit
from uuid import uuid4

import requests
from probe_baidu_netdisk import secure_json
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

ROOT = Path(__file__).resolve().parents[2]
STAGE = "start"


class APIError(Exception):
    def __init__(self, errno):
        self.errno = errno if isinstance(errno, int) else "UNEXPECTED_ERROR"


def checked(response):
    response.raise_for_status()
    value = response.json()
    if value.get("errno", 0) != 0:
        raise APIError(value["errno"])
    return value


def main():
    global STAGE
    logging.disable(logging.CRITICAL)
    auth = secure_json("baidu-netdisk-oauth.dpapi")
    folder = ROOT / "var/runs/baidu-netdisk"
    folder.mkdir(parents=True, exist_ok=True)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", nargs="?", default="upload", choices=["upload", "verify"])
    parser.add_argument("--root-folder", action="store_true", help="验证已授权的 /王大猪/找书商铺")
    args = parser.parse_args()
    record_name = "root-upload-result.json" if args.root_folder else "upload-result.json"
    if args.action == "verify":
        STAGE = "file_metadata"
        record = json.loads((folder / record_name).read_text("utf8"))
        meta = checked(
            requests.get(
                "https://pan.baidu.com/rest/2.0/xpan/multimedia",
                params={
                    "access_token": auth["access_token"],
                    "method": "filemetas",
                    "fsids": json.dumps([record["fs_id"]]),
                    "dlink": 1,
                },
                timeout=30,
            )
        )
        link = meta["list"][0]["dlink"]
        STAGE = "download_back"
        for _ in range(6):
            parts = urlsplit(link)
            host = parts.hostname or ""
            if not any(
                host == suffix or host.endswith("." + suffix)
                for suffix in ["baidu.com", "baidupcs.com", "bcebos.com"]
            ):
                raise RuntimeError("UNEXPECTED_FILE_HOST")
            link = urlunsplit(parts._replace(scheme="https"))
            with requests.get(
                link,
                # 文件服务入口需携带当前 OAuth 授权；只发给明确的百度 PCS 域名。
                params={"access_token": auth["access_token"]}
                if host in {"d.pcs.baidu.com", "pcs.baidu.com", "pan.baidu.com"}
                else None,
                headers={"User-Agent": "pan.baidu.com"},
                timeout=30,
                allow_redirects=False,
                stream=True,
            ) as response:
                if response.status_code in {301, 302, 303, 307, 308}:
                    link = urljoin(link, response.headers["Location"])
                    continue
                response.raise_for_status()
                data = response.raw.read(2 * 1024 * 1024 + 1)
                if (
                    len(data) != record["size"]
                    or hashlib.sha256(data).hexdigest() != record["sha256"]
                ):
                    raise RuntimeError("ROUNDTRIP_HASH_MISMATCH")
                if len(PdfReader(io.BytesIO(data)).pages) != 1:
                    raise RuntimeError("PDF_PAGE_MISMATCH")
                destination = (
                    "root-downloaded-test.pdf" if args.root_folder else "downloaded-test.pdf"
                )
                (folder / destination).write_bytes(data)
                print(
                    json.dumps(
                        {
                            "download_back": True,
                            "sha256_matches": True,
                            "pdf_pages": 1,
                            "bytes": len(data),
                        }
                    )
                )
                return
        raise RuntimeError("TOO_MANY_REDIRECTS")
    identifier = uuid4().hex
    writer = PdfWriter()
    page = writer.add_blank_page(width=595, height=842)
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})}
    )
    stream = DecodedStreamObject()
    stream.set_data(
        b"BT /F1 16 Tf 50 760 Td (Bookfinder API upload validation) Tj "
        b"0 -30 Td (Generated test PDF. No customer data.) Tj ET"
    )
    page[NameObject("/Contents")] = writer._add_object(stream)
    writer.add_metadata({"/Title": "Bookfinder API validation"})
    buffer = io.BytesIO()
    writer.write(buffer)
    data = buffer.getvalue()
    local = folder / ("test-" + identifier + ".pdf")
    local.write_bytes(data)
    assert len(PdfReader(io.BytesIO(data)).pages) == 1
    remote = "/apps/找书工作台/接口验证_" + identifier + ".pdf"
    if args.root_folder:
        # 用户已明确指定根目录此位置；与官方 bdpan Skill 的应用目录授权相互独立。
        directory = "/王大猪/找书商铺"
        remote = directory + "/网盘接口验证（自制测试PDF）.pdf"
        STAGE = "check_root_directory"
        query = {"access_token": auth["access_token"]}
        result = requests.get(
            "https://pan.baidu.com/rest/2.0/xpan/file",
            params={**query, "method": "list", "dir": directory, "limit": 1000},
            timeout=30,
        ).json()
        if result.get("errno") == -9:
            checked(
                requests.post(
                    "https://pan.baidu.com/rest/2.0/xpan/file",
                    params={**query, "method": "create"},
                    data={"path": directory, "isdir": 1, "rtype": 0},
                    timeout=30,
                )
            )
        elif result.get("errno") != 0:
            raise APIError(result.get("errno"))
        elif len(result.get("list", [])) >= 1000 or any(
            item.get("path") == remote for item in result.get("list", [])
        ):
            # 测试目标已存在时直接停止；回验请显式使用 verify，不覆盖或重命名。
            raise RuntimeError("TARGET_NOT_PROVEN_ABSENT")
    md5 = hashlib.md5(data).hexdigest()
    query = {"access_token": auth["access_token"]}
    session = requests.Session()
    STAGE = "precreate"
    pre = checked(
        session.post(
            "https://pan.baidu.com/rest/2.0/xpan/file",
            params={**query, "method": "precreate"},
            data={
                "path": remote,
                "size": len(data),
                "isdir": 0,
                "autoinit": 1,
                "block_list": json.dumps([md5]),
                "rtype": 0,
            },
            timeout=30,
        )
    )
    uploadid = pre["uploadid"]
    STAGE = "slice_upload"
    part = checked(
        session.post(
            "https://d.pcs.baidu.com/rest/2.0/pcs/superfile2",
            params={
                **query,
                "method": "upload",
                "type": "tmpfile",
                "path": remote,
                "uploadid": uploadid,
                "partseq": 0,
            },
            files={"file": ("test.pdf", data, "application/pdf")},
            timeout=60,
        )
    )
    if part.get("md5") != md5:
        raise RuntimeError("SLICE_HASH_MISMATCH")
    STAGE = "create_file"
    value = checked(
        session.post(
            "https://pan.baidu.com/rest/2.0/xpan/file",
            params={**query, "method": "create"},
            data={
                "path": remote,
                "size": len(data),
                "isdir": 0,
                "uploadid": uploadid,
                "block_list": json.dumps([md5]),
                "rtype": 0,
            },
            timeout=30,
        )
    )
    if value.get("size") != len(data) or not value.get("fs_id"):
        raise RuntimeError("FILE_METADATA_MISMATCH")
    record = {
        "fs_id": value["fs_id"],
        "path": value["path"],
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "local_file": str(local.relative_to(ROOT)),
    }
    (folder / record_name).write_text(
        json.dumps(record, ensure_ascii=False, indent=2), encoding="utf8"
    )
    print(
        json.dumps(
            {
                "uploaded": True,
                "pages": 1,
                "bytes": len(data),
                "slice_hash_verified": True,
                "file_id_recorded": True,
            }
        )
    )


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(
            json.dumps(
                {
                    "status": "failed",
                    "stage": STAGE,
                    "error_type": type(exc).__name__,
                    "errno": getattr(exc, "errno", None),
                    "http_status": getattr(getattr(exc, "response", None), "status_code", None),
                }
            )
        )
        raise SystemExit(1) from None
