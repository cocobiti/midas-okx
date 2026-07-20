import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime
from pathlib import Path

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
            database.record_trade({
                "symbol": "MSFT",
                "direction": "long",
                "entry_price": 500,
                "reason": "尚未平仓的信号场景",
            })

            with closing(sqlite3.connect(db_path)) as conn:
                row = conn.execute(
                    "SELECT gross_pnl, commission, pnl FROM trades"
                ).fetchone()
            self.assertEqual(row, (20.0, 0.70, 19.30))
            summary = database.get_pnl_summary(days=1)
            self.assertEqual(summary["total_trades"], 1)
            self.assertEqual(summary["wins"], 1)
            self.assertEqual(summary["total_pnl"], 19.30)
            del database
            __import__("gc").collect()


if __name__ == "__main__":
    unittest.main()
