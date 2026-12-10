"""公开网页回复不能要求用户付费，但可以讨论正常的第三方服务。"""

import unittest

from bookfinder_shop.agent.reply_policy import ReplyPolicyError, validate_customer_text


class ReplyPolicyTests(unittest.TestCase):
    def test_third_party_reservation(self):
        validate_customer_text("去博物馆之前，可以先在官网下单预约门票。")

    def test_no_paywall_for_book_links(self):
        with self.assertRaises(ReplyPolicyError):
            validate_customer_text("付款后我发给你链接。")
