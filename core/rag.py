"""
RAG 经验库 v2

改进：
1. 交易经验向量化存储（Chroma）
2. 决策时检索相似历史场景
3. 相似场景结果作为辅助参考信号
"""

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from typing import Optional, List, Dict

try:
    import chromadb
    from chromadb.config import Settings as ChromaSettings
    HAS_CHROMA = True
except ImportError:
    HAS_CHROMA = False


class ExperienceDB:
    """交易经验库"""

    def __init__(self, db_path: str = "data/experience.db"):
        self.db_path = db_path
        self._init_sqlite()

        # Chroma 向量库
        self.chroma_client = None
        self.chroma_collection = None
        if HAS_CHROMA:
            try:
                self.chroma_client = chromadb.Client(
                    ChromaSettings(persist_directory="data/chroma", anonymized_telemetry=False)
                )
                self.chroma_collection = self.chroma_client.get_or_create_collection(
                    name="trade_scenes",
                    metadata={"hnsw:space": "cosine"},
                )
            except Exception:
                pass

    # ─── SQLite 存储 ───
    def _init_sqlite(self):
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS trades (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    symbol TEXT,
                    direction TEXT,
                    entry_time TEXT,
                    entry_price REAL,
                    exit_time TEXT,
                    exit_price REAL,
                    gross_pnl REAL,
                    commission REAL DEFAULT 0,
                    pnl REAL,
                    pnl_pct REAL,
                    reason TEXT,
                    review TEXT,
                    scene_vector TEXT
                )
            """)
            columns = {
                row[1] for row in conn.execute("PRAGMA table_info(trades)").fetchall()
            }
            if "gross_pnl" not in columns:
                conn.execute("ALTER TABLE trades ADD COLUMN gross_pnl REAL")
            if "commission" not in columns:
                conn.execute("ALTER TABLE trades ADD COLUMN commission REAL DEFAULT 0")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS strategy_weights (
                    date TEXT PRIMARY KEY,
                    weights TEXT
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS daily_pnl (
                    date TEXT PRIMARY KEY,
                    pnl REAL,
                    total_trades INTEGER,
                    win_rate REAL
                )
            """)
            conn.commit()

    def record_trade(self, trade: dict):
        """记录一笔交易"""
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                """INSERT INTO trades 
                (symbol, direction, entry_time, entry_price, exit_time, exit_price,
                 gross_pnl, commission, pnl, pnl_pct, reason, scene_vector)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    trade.get("symbol"),
                    trade.get("direction"),
                    trade.get("entry_time", datetime.now().isoformat()),
                    trade.get("entry_price"),
                    trade.get("exit_time"),
                    trade.get("exit_price"),
                    trade.get("gross_pnl", trade.get("pnl")),
                    trade.get("commission", 0),
                    trade.get("pnl"),
                    trade.get("pnl_pct"),
                    trade.get("reason", ""),
                    trade.get("scene_vector"),
                ),
            )
            conn.commit()

        # 向量化存储
        scene = trade.get("scene_vector")
        if scene and self.chroma_collection:
            try:
                self.chroma_collection.add(
                    ids=[str(trade.get("id", datetime.now().timestamp()))],
                    documents=[json.dumps(trade, ensure_ascii=False)],
                    metadatas=[{"symbol": trade.get("symbol", ""), "pnl": trade.get("pnl", 0)}],
                )
            except Exception:
                pass

    def record_daily_pnl(self, date_str: str, pnl: float, total_trades: int, win_rate: float):
        """记录当天的总盈亏，供周报月报使用"""
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                """INSERT OR REPLACE INTO daily_pnl (date, pnl, total_trades, win_rate)
                   VALUES (?, ?, ?, ?)""",
                (date_str, pnl, total_trades, win_rate)
            )
            conn.commit()

    # ─── 相似场景检索 ───
    def retrieve_similar(
        self, symbol: str, query_text: str, top_k: int = 3
    ) -> List[dict]:
        """
        检索历史相似场景，用于辅助决策
        query_text: 当前市场场景描述（如 "AAPL RSI=28 VWAP之下 ADX=32 ..."）
        返回相似交易记录列表
        """
        if not self.chroma_collection:
            return []

        try:
            results = self.chroma_collection.query(
                query_texts=[query_text],
                n_results=top_k,
                where={"symbol": symbol},
            )
            if not results or not results.get("documents") or not results["documents"][0]:
                return []

            records = []
            for i, doc in enumerate(results["documents"][0]):
                try:
                    record = json.loads(doc)
                    distance = results.get("distances", [[0]] * top_k)[0][i]
                    record["similarity"] = round(1 - distance, 4) if distance else 0
                    records.append(record)
                except json.JSONDecodeError:
                    continue
            return records
        except Exception:
            return []

    def similar_scene_signal(self, symbol: str, query_text: str) -> float:
        """
        基于相似场景生成辅助信号 (0-1)
        相似场景胜率高 → 偏多（>0.5）；败率高 → 偏空（<0.5）
        """
        similar = self.retrieve_similar(symbol, query_text, top_k=5)
        if not similar:
            return 0.5

        wins = sum(1 for r in similar if r.get("pnl", 0) > 0)
        total = len(similar)

        if total == 0:
            return 0.5

        # 胜率高 → 信号偏多
        win_rate = wins / total
        if win_rate >= 0.6:
            return 0.7
        elif win_rate <= 0.4:
            return 0.3
        return 0.5

    # ─── 统计查询 ───
    def get_pnl_summary(self, days: int = 1) -> dict:
        """获取 PnL 汇总"""
        since = (datetime.now() - timedelta(days=days)).isoformat()
        with closing(sqlite3.connect(self.db_path)) as conn:
            rows = conn.execute(
                "SELECT * FROM trades WHERE exit_time >= ? AND pnl IS NOT NULL", (since,)
            ).fetchall()
            col_names = [d[1] for d in conn.execute("PRAGMA table_info(trades)")]
            trades = [dict(zip(col_names, r)) for r in rows]

        wins = [t for t in trades if t.get("pnl", 0) > 0]
        losses = [t for t in trades if t.get("pnl", 0) <= 0]
        symbols_traded = list(set([t.get("symbol") for t in trades if t.get("symbol")]))

        return {
            "total_trades": len(trades),
            "symbols": symbols_traded,
            "wins": len(wins),
            "losses": len(losses),
            "win_rate": f"{(len(wins) / len(trades) * 100):.1f}%" if trades else "0%",
            "total_pnl": round(sum(t.get("pnl", 0) for t in trades), 2),
            "avg_win": round(sum(t.get("pnl", 0) for t in wins) / len(wins), 2) if wins else 0,
            "avg_loss": round(sum(t.get("pnl", 0) for t in losses) / len(losses), 2) if losses else 0,
        }

    def get_strategy_weights_stats(self) -> dict:
        """获取各层策略的统计表现，返回权重调整建议"""
        with closing(sqlite3.connect(self.db_path)) as conn:
            rows = conn.execute("SELECT reason, pnl FROM trades").fetchall()

        layer_pnl = {
            "trend": [],
            "mean_rev": [],
            "liquidity": [],
            "mtf": [],
            "news": [],
        }

        for reason, pnl in rows:
            for layer in layer_pnl:
                if layer in (reason or "").lower():
                    layer_pnl[layer].append(pnl)

        stats = {}
        for layer, pnls in layer_pnl.items():
            if pnls:
                wins = sum(1 for p in pnls if p > 0)
                stats[layer] = {
                    "count": len(pnls),
                    "win_rate": round(wins / len(pnls), 3),
                    "total_pnl": round(sum(pnls), 2),
                }
            else:
                stats[layer] = {"count": 0, "win_rate": 0, "total_pnl": 0}

        # 建议权重：按 win_rate 归一化
        wrs = {k: v["win_rate"] + 0.01 for k, v in stats.items()}
        total = sum(wrs.values()) or 1
        suggested = {k: round(v / total, 2) for k, v in wrs.items()}

        return {
            "per_layer_stats": stats,
            "suggested_weights": suggested,
            "current_weights": {"trend": 0.25, "mean_rev": 0.20, "liquidity": 0.15, "mtf": 0.20, "news": 0.20},
        }
