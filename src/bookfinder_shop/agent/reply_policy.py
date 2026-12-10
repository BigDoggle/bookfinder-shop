"""发送前检查网页回复；保留模型改写机会，不用替换词伪造业务进展。"""

import re


class ReplyPolicyError(ValueError):
    pass


WEB_INTERNAL = re.compile(
    r"任务编号|(?:内部|本服务|我们)(?:的)?(?:数据库|接口调用)|后台重试|"
    r"(?:我|我们|后台)?(?:已经|已|正在|开始|还在)(?:为您|帮你|替你)?(?:下载|上传)|"
    r"(?:下载|上传)(?:好了|好啦|完成|成功|失败|进度)",
    re.I,
)
PAYMENT_CLAIM = re.compile(
    r"(?:已|确认|查到).{0,8}(?:收到.{0,6}(?:款|付款)|收款|付款成功|支付成功|付款到账)|"
    r"收到(?:您的?|这笔)?(?:付)?款(?:了|啦|，|。|$)"
)
# 仅约束本助手的收费或交付承诺，第三方预约、购票等建议属于正常回答。
WEB_TRADE_REQUEST = re.compile(
    r"(?:付款|支付|下单)(?:后|之后|完成后).{0,8}(?:给|发).{0,4}(?:链接|书)|"
    r"(?:请|先|需要|麻烦)(?:您|你)?(?:先)?(?:给我(?:们)?转账|付款(?:给我|领取)|支付找书费|拍下本服务)"
)


def validate_customer_text(text):
    if WEB_INTERNAL.search(text):
        raise ReplyPolicyError("INTERNAL_PROCESS_DISCLOSURE")
    if WEB_TRADE_REQUEST.search(text):
        raise ReplyPolicyError("WEB_TRADE_REQUEST")
    if PAYMENT_CLAIM.search(text):
        raise ReplyPolicyError("UNVERIFIED_PAYMENT_CLAIM")
