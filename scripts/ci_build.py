"""为 Actions 当前提交生成不可覆盖的发布包和步骤输出。"""

import hashlib
import os
import re
import shutil
from pathlib import Path

from build_release import build


def main():
    root = Path(__file__).resolve().parents[1]
    sha = os.environ["GITHUB_SHA"]
    run, attempt = os.environ["GITHUB_RUN_ID"], os.environ["GITHUB_RUN_ATTEMPT"]
    if not re.fullmatch(r"[a-f0-9]{40}", sha) or not run.isdigit() or not attempt.isdigit():
        raise ValueError("Actions 版本标识不合法")
    release = f"gh-{sha[:12]}-{run}-{attempt}"
    directory = root / "var/releases"
    bundle = build(root, release, directory)
    controller = directory / "deploy.py"
    shutil.copyfile(root / "infra/azure/deploy.py", controller)
    values = {
        "release_id": release,
        "artifact_name": "bookfinder-" + release,
        "bundle_sha256": hashlib.sha256(bundle.read_bytes()).hexdigest(),
        "controller_sha256": hashlib.sha256(controller.read_bytes()).hexdigest(),
    }
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        for name, value in values.items():
            output.write(name + "=" + value + "\n")


if __name__ == "__main__":
    main()
