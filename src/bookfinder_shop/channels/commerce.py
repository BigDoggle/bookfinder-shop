"""平台交易端口：业务层只使用能力与核验结果，不接触平台接口或凭据。"""

from typing import Protocol


class CommercePort(Protocol):
    def context(self, cid): ...
    def verified(self, checkout_id): ...
    def request_sync(self, cid): ...
    def assert_purchase_change(self, cur, conversation): ...
    def validate_order_choice(self, cur, conversation, order_ref): ...


class UnsupportedCommerce:
    """未接入的平台关闭真实交易能力，不能自动退回模拟支付。"""

    def context(self, cid):
        return {"connected": False, "capabilities": [], "orders": []}

    def verified(self, checkout_id):
        return False

    def validate_order_choice(self, cur, conversation, order_ref):
        if order_ref:
            raise ValueError("COMMERCE_NOT_CONNECTED")

    def assert_purchase_change(self, cur, conversation):
        return None

    def request_sync(self, cid):
        raise ValueError("COMMERCE_NOT_CONNECTED")


def commerce_for(repository, channel) -> CommercePort:
    # 当前只需要进程内适配器；将来增加平台只扩展此入口，不部署额外网关服务。
    if channel == "xianyu":
        from .xianyu.commerce import XianyuCommerce

        return XianyuCommerce(repository)
    return UnsupportedCommerce()
