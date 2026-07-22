import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import core.rag as rag_module


class ExperienceCommissionTests(unittest.TestCase):
    def test_existing_database_is_migrated_and_stores_net_pnl(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as directory:
            db_path = Path(directory) / "experience.db"
            with closing(sqlite3.connect(db_path)) as conn:
                conn.execute(
                    """CREATE TABLE trades (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        symbol TEXT, direction TEXT, entry_time TEXT,
                        entry_price REAL, exit_time TEXT, exit_price REAL,
                        pnl REAL, pnl_pct REAL, reason TEXT, review TEXT,
                        scene_vector TEXT
                    )"""
                )
                conn.execute(
                    """INSERT INTO trades
                       (symbol, direction, entry_time, entry_price, reason, scene_vector)
                       VALUES ('MSFT', 'long', ?, 0, '历史信号场景', 'MSFT score=0.71')""",
                    (datetime.now().isoformat(),),
                )
                conn.commit()

            original = rag_module.HAS_CHROMA
            rag_module.HAS_CHROMA = False
            try:
                database = rag_module.ExperienceDB(str(db_path))
            finally:
                rag_module.HAS_CHROMA = original
            database.record_trade({
                "symbol": "AAPL",
                "direction": "long",
                "entry_price": 100,
                "exit_price": 102,
                "exit_time": datetime.now().isoformat(),
                "gross_pnl": 20,
                "commission": 0.70,
                "pnl": 19.30,
                "pnl_pct": 1.93,
                "signal_layers": {
                    "trend": 0.8, "mean_rev": 0.6, "liquidity": 0.5,
                    "mtf": 0.7, "news": 0.4,
                },
                "regime": "trend_up",
                "signal_score": 0.71,
            })
            database.record_signal_scene({
                "symbol": "MSFT",
                "score": 0.69,
                "layers": {"trend": 0.8},
                "action_result": "未达到自动开仓阈值",
            })

            with closing(sqlite3.connect(db_path)) as conn:
                row = conn.execute(
                    "SELECT gross_pnl, commission, pnl, regime, signal_score FROM trades"
                ).fetchone()
                trade_count = conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0]
                scene_count = conn.execute("SELECT COUNT(*) FROM signal_scenes").fetchone()[0]
            self.assertEqual(row, (20.0, 0.70, 19.30, "trend_up", 0.71))
            self.assertEqual(trade_count, 1)
            self.assertEqual(scene_count, 2)
            signal_summary = database.get_signal_summary(
                datetime.now(ZoneInfo("America/New_York")).strftime("%Y-%m-%d")
            )
            self.assertGreaterEqual(signal_summary["observations"], 1)
            self.assertEqual(signal_summary["strong_count"], 0)
            summary = database.get_pnl_summary(days=1)
            self.assertEqual(summary["total_trades"], 1)
            self.assertEqual(summary["wins"], 1)
            self.assertEqual(summary["total_pnl"], 19.30)
            del database
            __import__("gc").collect()

    def test_weight_proposal_uses_layer_attribution_and_supports_rollback(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as directory:
            db_path = Path(directory) / "experience.db"
            original = rag_module.HAS_CHROMA
            rag_module.HAS_CHROMA = False
            try:
                database = rag_module.ExperienceDB(str(db_path))
            finally:
                rag_module.HAS_CHROMA = original

            for index in range(30):
                won = index % 2 == 0
                database.record_trade({
                    "symbol": "AAPL",
                    "direction": "long",
                    "entry_price": 100,
                    "exit_price": 101 if won else 99,
                    "exit_time": datetime.now().isoformat(),
                    "gross_pnl": 10 if won else -10,
                    "commission": 0.5,
                    "pnl": 9.5 if won else -10.5,
                    "pnl_pct": 0.1 if won else -0.1,
                    "signal_layers": {
                        "trend": 0.9 if won else 0.1,
                        "mean_rev": 0.5,
                        "liquidity": 0.55,
                        "mtf": 0.6,
                        "news": 0.1 if won else 0.9,
                    },
                    "regime": "trend_up",
                    "signal_score": 0.7,
                })

            current = {
                "trend": 0.25, "mean_rev": 0.20, "liquidity": 0.15,
                "mtf": 0.20, "news": 0.20,
            }
            stats = database.get_strategy_weights_stats(
                current, days=90, min_trades=30, max_step=0.05
            )
            self.assertTrue(stats["eligible"])
            self.assertEqual(stats["sample_size"], 30)
            self.assertGreater(
                stats["per_layer_stats"]["trend"]["predictive_quality"],
                stats["per_layer_stats"]["news"]["predictive_quality"],
            )
            self.assertGreater(stats["suggested_weights"]["trend"], current["trend"])
            self.assertLessEqual(
                max(abs(stats["suggested_weights"][key] - current[key]) for key in current),
                0.0501,
            )
            self.assertAlmostEqual(sum(stats["suggested_weights"].values()), 1.0, places=4)

            created = database.create_weight_proposal(
                current, days=90, min_trades=30, max_step=0.05
            )
            self.assertTrue(created["created"])
            proposal = database.get_latest_weight_proposal("pending")
            self.assertEqual(proposal["sample_size"], 30)
            database.decide_weight_proposal(proposal["proposal_id"], "applied")
            self.assertIsNone(database.get_latest_weight_proposal("pending"))
            database.decide_weight_proposal(proposal["proposal_id"], "rolled_back")
            self.assertEqual(
                database.get_latest_weight_proposal("rolled_back")["proposal_id"],
                proposal["proposal_id"],
            )
            del database
            __import__("gc").collect()


if __name__ == "__main__":
    unittest.main()
