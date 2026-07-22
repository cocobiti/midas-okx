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
            })
            database.record_signal_scene({
                "symbol": "MSFT",
                "score": 0.69,
                "layers": {"trend": 0.8},
                "action_result": "未达到自动开仓阈值",
            })

            with closing(sqlite3.connect(db_path)) as conn:
                row = conn.execute(
                    "SELECT gross_pnl, commission, pnl FROM trades"
                ).fetchone()
                trade_count = conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0]
                scene_count = conn.execute("SELECT COUNT(*) FROM signal_scenes").fetchone()[0]
            self.assertEqual(row, (20.0, 0.70, 19.30))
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


if __name__ == "__main__":
    unittest.main()
