"""发送前检查客服表达；保留模型改写机会，不用替换词伪造业务进展。"""

import re


class ReplyPolicyError(ValueError):
    pass


INTERNAL = re.compile(
    r"Z[ -]?Library|安娜书库|EAPI|任务编号|数据库|接口调用|后台重试|"
    r"(?:我|我们|后台).{0,10}(?:下载|上传)|"
    r"(?:已经|已|正在|还在|开始|等待).{0,6}(?:下载|上传)|"
    r"(?:下载|上传)(?:好了|好啦|完成|成功|失败|进度|中)|"
    r"(?:文件|资源|PDF).{0,8}(?:下好|下完|传好|传完)|"
    r"prepare_book|inspect_book_pages|get_download|NEEDS_REVIEW",
    re.I,
)
WEB_INTERNAL = re.compile(
    r"任务编号|(?:内部|本服务|我们)(?:的)?(?:数据库|接口调用)|后台重试|"
    r"prepare_book|inspect_book_pages|get_download|"
    r"(?:我|我们|后台)?(?:已经|已|正在|开始|还在)(?:为您|帮你|替你)?(?:下载|上传)|"
    r"(?:下载|上传)(?:好了|好啦|完成|成功|失败|进度)",
    re.I,
)
PAYMENT_CLAIM = re.compile(
    r"(?:已|确认|查到).{0,8}(?:收到.{0,6}(?:款|付款)|收款|付款成功|支付成功|付款到账)|"
    r"收到(?:您的?|这笔)?(?:付)?款(?:了|啦|，|。|$)"
)
PRICE_CLAIM = re.compile(
    r"已(?:经)?(?:给您)?(?:改好|改为|改成)|(?:价格|金额|总价).{0,5}改好了(?!再)|改价成功"
)
WEB_TRADE_REQUEST = re.compile(
    r"(?<![不无])(?:请|先|需要|可以|麻烦|记得|之后|再)"
    r"[^，。；！？]{0,8}(?:付款|支付|拍下|下单|转账|扫码付)|"
    r"(?:付款|支付|下单)(?:后|之后|完成后).{0,8}(?:给|发).{0,4}(?:链接|书)"
)


def validate_customer_text(
    text, *, payment_verified=False, price_verified=False, web_chat=False, trusted_web_links=False
):
    if (WEB_INTERNAL if web_chat else INTERNAL).search(text):
        raise ReplyPolicyError("INTERNAL_PROCESS_DISCLOSURE")
    # 来源链接与交易分享由发送层附加，禁止模型自行写入网址。
    if not (web_chat and trusted_web_links) and re.search(
        r"https?://|pan\.baidu\.com|提取码\s*[:：]", text, re.I
    ):
        raise ReplyPolicyError("UNTRUSTED_DELIVERY_REFERENCE")
    if web_chat and WEB_TRADE_REQUEST.search(text):
        raise ReplyPolicyError("WEB_TRADE_REQUEST")
    if not payment_verified and PAYMENT_CLAIM.search(text):
        raise ReplyPolicyError("UNVERIFIED_PAYMENT_CLAIM")
    if not price_verified and PRICE_CLAIM.search(text):
        raise ReplyPolicyError("UNVERIFIED_PRICE_CLAIM")
