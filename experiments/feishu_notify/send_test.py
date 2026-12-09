"""向指定飞书用户发一条文本，确认主动通知路线。凭据只从环境变量读取，不写日志。"""

import os
import sys
from datetime import datetime, timedelta, timezone

from bookfinder_shop.agent.alerts import FeishuClient


def main():
    missing = [
        name
        for name in ("FEISHU_APP_ID", "FEISHU_APP_SECRET", "FEISHU_RECEIVE_ID")
        if not os.environ.get(name)
    ]
    if missing:
        print("missing " + ",".join(missing))
        return 1
    text = os.environ.get("FEISHU_TEXT")
    if not text:
        now = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")
        text = f"找书服务通知测试（{now}）。这条只用来确认能主动发到你的飞书，不代表某次找书出错。"
    try:
        message_id = FeishuClient.from_env().send_text(text)
    except Exception as exc:
        print(exc)
        return 1
    print(f"sent message_id={message_id}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
