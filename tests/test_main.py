import unittest
import os
from datetime import datetime, timezone

os.environ.setdefault("MIMO_API_KEY", "test-key")
os.environ.setdefault("DEEPSEEK_API_KEY", "test-key")
os.environ.setdefault("GEMINI_API_KEY", "test-key")

from main import (
    format_push_card,
    market_data_type_label,
    new_york_date,
    should_attach_trade_controls,
    split_telegram_text,
    tg_html,
    trading_pause_reason_label,
)


class MainTests(unittest.TestCase):
    def test_market_data_labels_do_not_claim_requested_realtime_is_verified(self):
        self.assertIn("实际权限", market_data_type_label(1))
        self.assertEqual(market_data_type_label(3), "延迟行情")

    def test_new_york_date_ignores_server_timezone(self):
        self.assertEqual(
            new_york_date(datetime(2026, 7, 21, 3, 30, tzinfo=timezone.utc)),
            "2026-07-20",
        )
        self.assertEqual(
            new_york_date(datetime(2026, 7, 21, 5, 0, tzinfo=timezone.utc)),
            "2026-07-21",
        )

    def test_telegram_bold_does_not_cross_lines(self):
        rendered = tg_html("**first**\nbody\n**second**")
        self.assertEqual(rendered, "<b>first</b>\nbody\n<b>second</b>")
        unmatched = tg_html("**unclosed\nbody\n**second**")
        self.assertNotIn("<b>unclosed\nbody", unmatched)

    def test_push_notifications_render_as_safe_html_cards(self):
        rendered = format_push_card("🚨 [风控告警]\n账户：<unknown>\n已暂停新开仓")
        self.assertIn("<b>🚨 [风控告警]</b>", rendered)
        self.assertIn("<b>账户：</b>&lt;unknown&gt;", rendered)
        self.assertNotIn("<unknown>", rendered)
        self.assertTrue(should_attach_trade_controls(rendered))

    def test_pause_reason_is_presented_in_chinese(self):
        self.assertEqual(
            trading_pause_reason_label("daily_loss_limit"),
            "日内亏损达到风控上限",
        )
        self.assertIn(
            "重连",
            trading_pause_reason_label("reconnect_restore_failed:no balance"),
        )

    def test_long_telegram_messages_are_split_without_data_loss(self):
        value = ("一段分析内容\n" * 900).strip()
        chunks = split_telegram_text(value, limit=500)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(chunk) <= 500 for chunk in chunks))
        self.assertEqual("".join(chunks).replace("\n", ""), value.replace("\n", ""))


if __name__ == "__main__":
    unittest.main()
