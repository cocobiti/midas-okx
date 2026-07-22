"""
RAG 经验库 v2

改进：
1. 交易经验向量化存储（Chroma）
2. 决策时检索相似历史场景
3. 相似场景结果作为辅助参考信号
"""

import json
import math
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from typing import Optional, List, Dict
from zoneinfo import ZoneInfo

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
                    scene_vector TEXT,
                    signal_layers TEXT,
                    regime TEXT,
                    signal_score REAL
                )
            """)
            columns = {
                row[1] for row in conn.execute("PRAGMA table_info(trades)").fetchall()
            }
            if "gross_pnl" not in columns:
                conn.execute("ALTER TABLE trades ADD COLUMN gross_pnl REAL")
            if "commission" not in columns:
                conn.execute("ALTER TABLE trades ADD COLUMN commission REAL DEFAULT 0")
            if "signal_layers" not in columns:
                conn.execute("ALTER TABLE trades ADD COLUMN signal_layers TEXT")
            if "regime" not in columns:
                conn.execute("ALTER TABLE trades ADD COLUMN regime TEXT")
            if "signal_score" not in columns:
                conn.execute("ALTER TABLE trades ADD COLUMN signal_score REAL")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS strategy_weights (
                    date TEXT PRIMARY KEY,
                    weights TEXT,
                    current_weights TEXT,
                    metrics TEXT,
                    sample_size INTEGER DEFAULT 0,
                    status TEXT DEFAULT 'pending',
                    created_at TEXT,
                    decided_at TEXT
                )
            """)
            proposal_columns = {
                row[1] for row in conn.execute("PRAGMA table_info(strategy_weights)").fetchall()
            }
            proposal_migrations = {
                "current_weights": "TEXT",
                "metrics": "TEXT",
                "sample_size": "INTEGER DEFAULT 0",
                "status": "TEXT DEFAULT 'pending'",
                "created_at": "TEXT",
                "decided_at": "TEXT",
            }
            for column, declaration in proposal_migrations.items():
                if column not in proposal_columns:
                    conn.execute(
                        f"ALTER TABLE strategy_weights ADD COLUMN {column} {declaration}"
                    )
            conn.execute(
                """UPDATE strategy_weights SET status='legacy'
                   WHERE current_weights IS NULL AND COALESCE(status, 'pending')='pending'"""
            )
            conn.execute("""
                CREATE TABLE IF NOT EXISTS daily_pnl (
                    date TEXT PRIMARY KEY,
                    pnl REAL,
                    total_trades INTEGER,
                    win_rate REAL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS signal_scenes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_trade_id INTEGER UNIQUE,
                    observed_at TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    score REAL,
                    layers TEXT,
                    action_result TEXT,
                    executed INTEGER NOT NULL DEFAULT 0,
                    scene_vector TEXT
                )
            """)
            # Older versions wrote signal previews into the completed-trades table.
            # Move them once so win-rate/PnL/RAG statistics only contain real exits.
            incomplete = conn.execute(
                """SELECT id, symbol, entry_time, reason, scene_vector
                   FROM trades WHERE pnl IS NULL"""
            ).fetchall()
            for row_id, symbol, observed_at, reason, scene in incomplete:
                conn.execute(
                    """INSERT OR IGNORE INTO signal_scenes
                       (source_trade_id, observed_at, symbol, score, layers,
                        action_result, executed, scene_vector)
                       VALUES (?, ?, ?, NULL, NULL, ?, 0, ?)""",
                    (
                        row_id,
                        self._utc_timestamp(observed_at),
                        str(symbol or "UNKNOWN").upper(),
                        reason or "历史信号场景迁移",
                        scene or reason or "",
                    ),
                )
            if incomplete:
                conn.execute("DELETE FROM trades WHERE pnl IS NULL")

            # Server-local naive timestamps used Asia/Shanghai before UTC was enforced.
            for row_id, entry_time, exit_time in conn.execute(
                "SELECT id, entry_time, exit_time FROM trades"
            ).fetchall():
                conn.execute(
                    "UPDATE trades SET entry_time=?, exit_time=? WHERE id=?",
                    (
                        self._utc_timestamp(entry_time),
                        self._utc_timestamp(exit_time),
                        row_id,
                    ),
                )
            conn.commit()

    @staticmethod
    def _utc_timestamp(value) -> str:
        if not value:
            return datetime.now(timezone.utc).isoformat()
        try:
            parsed = datetime.fromisoformat(str(value))
        except (TypeError, ValueError):
            return datetime.now(timezone.utc).isoformat()
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=ZoneInfo("Asia/Shanghai"))
        return parsed.astimezone(timezone.utc).isoformat()

    def record_trade(self, trade: dict):
        """记录一笔已平仓交易；信号预览必须写入 signal_scenes。"""
        if trade.get("pnl") is None or not trade.get("exit_time"):
            raise ValueError("record_trade 仅接受已平仓交易，请使用 record_signal_scene")
        with closing(sqlite3.connect(self.db_path)) as conn:
            cursor = conn.execute(
                """INSERT INTO trades
                (symbol, direction, entry_time, entry_price, exit_time, exit_price,
                 gross_pnl, commission, pnl, pnl_pct, reason, scene_vector,
                 signal_layers, regime, signal_score)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    trade.get("symbol"),
                    trade.get("direction"),
                    self._utc_timestamp(trade.get("entry_time")),
                    trade.get("entry_price"),
                    self._utc_timestamp(trade.get("exit_time")),
                    trade.get("exit_price"),
                    trade.get("gross_pnl", trade.get("pnl")),
                    trade.get("commission", 0),
                    trade.get("pnl"),
                    trade.get("pnl_pct"),
                    trade.get("reason", ""),
                    trade.get("scene_vector"),
                    json.dumps(trade.get("signal_layers", {}), ensure_ascii=False, sort_keys=True),
                    str(trade.get("regime", "unknown"))[:40],
                    float(trade.get("signal_score", 0.5) or 0.5),
                ),
            )
            trade_id = int(cursor.lastrowid)
            conn.commit()

        # 向量化存储
        scene = trade.get("scene_vector")
        if scene and self.chroma_collection:
            try:
                self.chroma_collection.add(
                    ids=[f"trade-{trade_id}"],
                    documents=[json.dumps(trade, ensure_ascii=False)],
                    metadatas=[{
                        "symbol": trade.get("symbol", ""),
                        "pnl": float(trade.get("pnl")),
                    }],
                )
            except Exception:
                pass

    def record_signal_scene(self, scene: dict) -> None:
        """Record a market observation separately from completed trade outcomes."""
        symbol = str(scene.get("symbol") or "").strip().upper()
        if not symbol:
            raise ValueError("signal scene 缺少 symbol")
        layers = scene.get("layers", {})
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                """INSERT INTO signal_scenes
                   (observed_at, symbol, score, layers, action_result, executed, scene_vector)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    self._utc_timestamp(scene.get("observed_at")),
                    symbol,
                    float(scene.get("score", 0) or 0),
                    json.dumps(layers, ensure_ascii=False, sort_keys=True),
                    str(scene.get("action_result", ""))[:1000],
                    1 if scene.get("executed") else 0,
                    str(scene.get("scene_vector", "")),
                ),
            )
            # Detailed 5-minute observations are useful for threshold calibration,
            # but retaining more than 90 days only bloats the operational database.
            cutoff = (datetime.now(timezone.utc) - timedelta(days=90)).isoformat()
            conn.execute("DELETE FROM signal_scenes WHERE observed_at < ?", (cutoff,))
            conn.commit()

    def record_daily_pnl(self, date_str: str, pnl: float, total_trades: int, win_rate: float):
        """记录当天的总盈亏，供周报月报使用"""
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                """INSERT OR REPLACE INTO daily_pnl (date, pnl, total_trades, win_rate)
                   VALUES (?, ?, ?, ?)""",
                (date_str, pnl, total_trades, win_rate)
            )
            conn.commit()

    def get_signal_summary(
        self,
        trading_date: str,
        strong_threshold: float = 0.70,
        strong_sell_threshold: Optional[float] = None,
    ) -> dict:
        """Summarize one New York trading day's scans for threshold calibration."""
        short_threshold = (
            1.0 - float(strong_threshold)
            if strong_sell_threshold is None else float(strong_sell_threshold)
        )
        start_et = datetime.strptime(trading_date, "%Y-%m-%d").replace(
            tzinfo=ZoneInfo("America/New_York")
        )
        start_utc = start_et.astimezone(timezone.utc)
        end_utc = start_utc + timedelta(days=1)
        with closing(sqlite3.connect(self.db_path)) as conn:
            row = conn.execute(
                """SELECT COUNT(*), MAX(score), MIN(score),
                          SUM(CASE WHEN score >= ? OR score <= ? THEN 1 ELSE 0 END),
                          SUM(CASE WHEN (score >= ? AND score < ?)
                                     OR (score > ? AND score <= ?) THEN 1 ELSE 0 END)
                   FROM signal_scenes
                   WHERE observed_at >= ? AND observed_at < ?""",
                (
                    float(strong_threshold),
                    short_threshold,
                    max(0.0, float(strong_threshold) - 0.05),
                    float(strong_threshold),
                    short_threshold,
                    min(1.0, short_threshold + 0.05),
                    start_utc.isoformat(),
                    end_utc.isoformat(),
                ),
            ).fetchone()
            ranked = conn.execute(
                """SELECT symbol, score
                   FROM signal_scenes
                   WHERE observed_at >= ? AND observed_at < ?
                   ORDER BY ABS(score - 0.5) DESC""",
                (start_utc.isoformat(), end_utc.isoformat()),
            ).fetchall()
        top = []
        seen = set()
        for symbol, score in ranked:
            if symbol in seen:
                continue
            seen.add(symbol)
            top.append((symbol, score))
            if len(top) == 5:
                break
        return {
            "observations": int(row[0] or 0),
            "max_score": round(float(row[1] or 0), 4),
            "min_score": round(float(row[2] if row[2] is not None else 1), 4),
            "strong_count": int(row[3] or 0),
            "near_count": int(row[4] or 0),
            "top_symbols": [(symbol, round(float(score), 4)) for symbol, score in top],
        }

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
                    if record.get("pnl") is None or not record.get("exit_time"):
                        continue
                    distance = results.get("distances", [[0]] * top_k)[0][i]
                    record["similarity"] = (
                        round(max(0.0, 1.0 - float(distance)), 4)
                        if distance is not None else 0.5
                    )
                    records.append(record)
                except json.JSONDecodeError:
                    continue
            return records
        except Exception:
            return []

    def similar_scene_signal(self, symbol: str, query_text: str) -> float:
        """
        基于相似场景生成方向性辅助信号 (0-1)。
        多头盈利/空头亏损偏多；空头盈利/多头亏损偏空。
        """
        similar = self.retrieve_similar(symbol, query_text, top_k=5)
        if len(similar) < 3:
            return 0.5

        weighted_vote = 0.0
        total_weight = 0.0
        for record in similar:
            pnl = float(record.get("pnl", 0) or 0)
            direction = str(record.get("direction", "long")).lower()
            direction_vote = 1.0 if direction == "long" else -1.0
            outcome_vote = 1.0 if pnl > 0 else -1.0
            similarity = max(0.05, float(record.get("similarity", 0.5) or 0.5))
            weighted_vote += direction_vote * outcome_vote * similarity
            total_weight += similarity
        if total_weight <= 0:
            return 0.5
        directional_edge = max(-1.0, min(1.0, weighted_vote / total_weight))
        return round(0.5 + 0.20 * directional_edge, 4)

    # ─── 统计查询 ───
    def get_pnl_summary(self, days: int = 1) -> dict:
        """获取 PnL 汇总"""
        since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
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

    def get_strategy_weights_stats(
        self,
        current_weights: Optional[dict] = None,
        days: int = 90,
        min_trades: int = 30,
        max_step: float = 0.05,
    ) -> dict:
        """Build a bounded attribution proposal from completed, net-PnL trades."""
        keys = ("trend", "mean_rev", "liquidity", "mtf", "news")
        defaults = {
            "trend": 0.25, "mean_rev": 0.20, "liquidity": 0.15,
            "mtf": 0.20, "news": 0.20,
        }
        supplied = current_weights or defaults
        current = {key: float(supplied.get(key, defaults[key])) for key in keys}
        current_total = sum(current.values()) or 1.0
        current = {key: value / current_total for key, value in current.items()}
        since = (datetime.now(timezone.utc) - timedelta(days=max(7, int(days)))).isoformat()
        with closing(sqlite3.connect(self.db_path)) as conn:
            rows = conn.execute(
                """SELECT direction, pnl, signal_layers, regime
                   FROM trades
                   WHERE pnl IS NOT NULL AND exit_time >= ?
                     AND signal_layers IS NOT NULL AND signal_layers != ''""",
                (since,),
            ).fetchall()

        evidence = {
            key: {"weighted_quality": 0.0, "weight": 0.0, "count": 0}
            for key in keys
        }
        regime_counts = {}
        valid_trades = 0
        for direction, pnl, raw_layers, regime in rows:
            try:
                layers = json.loads(raw_layers) if isinstance(raw_layers, str) else raw_layers
            except (TypeError, json.JSONDecodeError):
                continue
            if not isinstance(layers, dict) or not all(key in layers for key in keys):
                continue
            try:
                pnl_value = float(pnl)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(pnl_value) or pnl_value == 0:
                continue
            valid_trades += 1
            regime_name = str(regime or "unknown")
            regime_counts[regime_name] = regime_counts.get(regime_name, 0) + 1
            direction_sign = 1.0 if str(direction).lower() == "long" else -1.0
            outcome_sign = 1.0 if pnl_value > 0 else -1.0
            for key in keys:
                try:
                    layer_score = float(layers[key])
                except (TypeError, ValueError):
                    continue
                if not math.isfinite(layer_score):
                    continue
                directional_prediction = direction_sign * (layer_score - 0.5) * 2.0
                directional_prediction = max(-1.0, min(1.0, directional_prediction))
                quality = 0.5 + 0.5 * directional_prediction * outcome_sign
                confidence = 0.25 + abs(directional_prediction)
                evidence[key]["weighted_quality"] += quality * confidence
                evidence[key]["weight"] += confidence
                evidence[key]["count"] += 1

        prior_strength = 10.0
        quality = {}
        per_layer = {}
        for key in keys:
            item = evidence[key]
            shrunk = (
                item["weighted_quality"] + 0.5 * prior_strength
            ) / (item["weight"] + prior_strength)
            quality[key] = shrunk
            per_layer[key] = {
                "count": item["count"],
                "predictive_quality": round(shrunk, 4),
            }

        raw_target = {
            key: current[key] * math.exp(3.0 * (quality[key] - 0.5))
            for key in keys
        }
        target_total = sum(raw_target.values()) or 1.0
        target = {key: raw_target[key] / target_total for key in keys}
        deltas = {key: target[key] - current[key] for key in keys}
        largest_delta = max((abs(value) for value in deltas.values()), default=0.0)
        scale = min(1.0, max(0.0, float(max_step)) / largest_delta) if largest_delta else 1.0
        suggested = {key: current[key] + deltas[key] * scale for key in keys}
        suggested = {key: round(value, 4) for key, value in suggested.items()}
        suggested[keys[-1]] = round(
            1.0 - sum(suggested[key] for key in keys[:-1]), 4
        )
        eligible = valid_trades >= max(1, int(min_trades))
        return {
            "eligible": eligible,
            "reason": (
                "候选权重已生成，等待人工批准"
                if eligible else f"有效归因成交 {valid_trades} 笔，至少需要 {min_trades} 笔"
            ),
            "sample_size": valid_trades,
            "lookback_days": int(days),
            "max_step": float(max_step),
            "per_layer_stats": per_layer,
            "regime_counts": regime_counts,
            "suggested_weights": suggested,
            "current_weights": {key: round(value, 4) for key, value in current.items()},
        }

    @staticmethod
    def _proposal_from_row(row) -> Optional[dict]:
        if not row:
            return None
        return {
            "proposal_id": row[0],
            "suggested_weights": json.loads(row[1] or "{}"),
            "current_weights": json.loads(row[2] or "{}"),
            "metrics": json.loads(row[3] or "{}"),
            "sample_size": int(row[4] or 0),
            "status": row[5] or "pending",
            "created_at": row[6] or row[0],
            "decided_at": row[7],
        }

    def get_latest_weight_proposal(self, status: Optional[str] = None) -> Optional[dict]:
        query = (
            "SELECT date, weights, current_weights, metrics, sample_size, status, "
            "created_at, decided_at FROM strategy_weights"
        )
        params = ()
        if status:
            query += " WHERE status=?"
            params = (status,)
        query += " ORDER BY COALESCE(created_at, date) DESC LIMIT 1"
        with closing(sqlite3.connect(self.db_path)) as conn:
            row = conn.execute(query, params).fetchone()
        return self._proposal_from_row(row)

    def create_weight_proposal(
        self,
        current_weights: dict,
        days: int = 90,
        min_trades: int = 30,
        max_step: float = 0.05,
    ) -> dict:
        existing = self.get_latest_weight_proposal("pending")
        if existing:
            return {"created": False, "reason": "已有待确认候选", "proposal": existing}
        stats = self.get_strategy_weights_stats(
            current_weights=current_weights,
            days=days,
            min_trades=min_trades,
            max_step=max_step,
        )
        if not stats["eligible"]:
            return {"created": False, "reason": stats["reason"], "stats": stats}
        created_at = datetime.now(timezone.utc).isoformat()
        proposal_id = datetime.now(timezone.utc).strftime("W%Y%m%dT%H%M%S%fZ")
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute(
                """INSERT INTO strategy_weights
                   (date, weights, current_weights, metrics, sample_size, status,
                    created_at, decided_at)
                   VALUES (?, ?, ?, ?, ?, 'pending', ?, NULL)""",
                (
                    proposal_id,
                    json.dumps(stats["suggested_weights"], sort_keys=True),
                    json.dumps(stats["current_weights"], sort_keys=True),
                    json.dumps(stats, ensure_ascii=False, sort_keys=True),
                    stats["sample_size"],
                    created_at,
                ),
            )
            conn.commit()
        proposal = self.get_latest_weight_proposal("pending")
        return {"created": True, "reason": stats["reason"], "proposal": proposal}

    def decide_weight_proposal(self, proposal_id: str, status: str) -> dict:
        if status not in {"applied", "rejected", "rolled_back"}:
            raise ValueError("无效的候选状态")
        expected = "applied" if status == "rolled_back" else "pending"
        with closing(sqlite3.connect(self.db_path)) as conn:
            cursor = conn.execute(
                """UPDATE strategy_weights SET status=?, decided_at=?
                   WHERE date=? AND status=?""",
                (status, datetime.now(timezone.utc).isoformat(), proposal_id, expected),
            )
            if cursor.rowcount != 1:
                raise ValueError("候选不存在或状态已改变")
            conn.commit()
        latest = self.get_latest_weight_proposal(status)
        if not latest or latest["proposal_id"] != proposal_id:
            raise ValueError("候选状态更新校验失败")
        return latest
