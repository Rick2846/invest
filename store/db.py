"""SQLite-backed persistence for cycles, orders, trades, and system events."""

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class TradeStore:
    def __init__(self, db_path: Path) -> None:
        db_path = Path(db_path)
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._create_tables()

    def _create_tables(self) -> None:
        cur = self._conn.cursor()
        cur.executescript("""
            CREATE TABLE IF NOT EXISTS cycles (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                cycle_type      TEXT,
                started_at      TEXT,
                finished_at     TEXT,
                equity_at_start REAL,
                equity_at_end   REAL,
                ai_summary      TEXT,
                raw_transcript  TEXT,
                token_usage     TEXT,
                api_cost        REAL
            );

            CREATE TABLE IF NOT EXISTS orders (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                cycle_id         INTEGER,
                alpaca_order_id  TEXT,
                symbol           TEXT,
                side             TEXT,
                qty              REAL,
                notional         REAL,
                order_type       TEXT,
                limit_price      REAL,
                stop_price       REAL,
                status           TEXT,
                ai_reasoning     TEXT,
                created_at       TEXT
            );

            CREATE TABLE IF NOT EXISTS trades (
                id                  INTEGER PRIMARY KEY,
                symbol              TEXT,
                entry_price         REAL,
                exit_price          REAL,
                qty                 REAL,
                pnl                 REAL,
                holding_time_hours  REAL,
                exit_reason         TEXT,
                closed_at           TEXT
            );

            CREATE TABLE IF NOT EXISTS events (
                id         INTEGER PRIMARY KEY,
                created_at TEXT,
                level      TEXT,
                message    TEXT
            );
        """)
        self._conn.commit()

    # ------------------------------------------------------------------
    # Cycles
    # ------------------------------------------------------------------

    def start_cycle(self, cycle_type: str, equity_at_start: float | None) -> int:
        cur = self._conn.cursor()
        cur.execute(
            "INSERT INTO cycles (cycle_type, started_at, equity_at_start) VALUES (?, ?, ?)",
            (cycle_type, _now_iso(), equity_at_start),
        )
        self._conn.commit()
        return cur.lastrowid

    def finish_cycle(
        self,
        cycle_id: int,
        equity_at_end: float | None,
        ai_summary: str,
        raw_transcript: str,
        token_usage: dict,
        api_cost: float,
    ) -> None:
        self._conn.execute(
            """UPDATE cycles
               SET finished_at=?, equity_at_end=?, ai_summary=?,
                   raw_transcript=?, token_usage=?, api_cost=?
               WHERE id=?""",
            (
                _now_iso(),
                equity_at_end,
                ai_summary,
                raw_transcript,
                json.dumps(token_usage),
                api_cost,
                cycle_id,
            ),
        )
        self._conn.commit()

    def recent_cycle_summaries(self, n: int = 5) -> list[dict]:
        cur = self._conn.execute(
            "SELECT id, cycle_type, started_at, ai_summary FROM cycles ORDER BY id DESC LIMIT ?",
            (n,),
        )
        return [dict(row) for row in cur.fetchall()]

    def cycles_between(self, start_iso: str, end_iso: str) -> list[dict]:
        cur = self._conn.execute(
            "SELECT * FROM cycles WHERE started_at >= ? AND started_at <= ? ORDER BY id",
            (start_iso, end_iso),
        )
        return [dict(row) for row in cur.fetchall()]

    # ------------------------------------------------------------------
    # Orders
    # ------------------------------------------------------------------

    def log_order(self, cycle_id: int, order: dict, ai_reasoning: str) -> None:
        self._conn.execute(
            """INSERT INTO orders
               (cycle_id, alpaca_order_id, symbol, side, qty, notional,
                order_type, limit_price, stop_price, status, ai_reasoning, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                cycle_id,
                order.get("id"),
                order.get("symbol"),
                order.get("side"),
                float(order["qty"]) if order.get("qty") is not None else None,
                float(order["notional"]) if order.get("notional") is not None else None,
                order.get("order_type") or order.get("type"),
                float(order["limit_price"]) if order.get("limit_price") is not None else None,
                float(order["stop_price"]) if order.get("stop_price") is not None else None,
                order.get("status"),
                ai_reasoning,
                order.get("created_at") or _now_iso(),
            ),
        )
        self._conn.commit()

    # ------------------------------------------------------------------
    # Trades
    # ------------------------------------------------------------------

    def log_trade(
        self,
        symbol: str,
        entry_price: float,
        exit_price: float,
        qty: float,
        pnl: float,
        holding_time_hours: float,
        exit_reason: str,
    ) -> None:
        self._conn.execute(
            """INSERT INTO trades
               (symbol, entry_price, exit_price, qty, pnl,
                holding_time_hours, exit_reason, closed_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (symbol, entry_price, exit_price, qty, pnl,
             holding_time_hours, exit_reason, _now_iso()),
        )
        self._conn.commit()

    def all_trades(self) -> list[dict]:
        cur = self._conn.execute("SELECT * FROM trades ORDER BY id")
        return [dict(row) for row in cur.fetchall()]

    # ------------------------------------------------------------------
    # Events
    # ------------------------------------------------------------------

    def log_event(self, level: str, message: str) -> None:
        self._conn.execute(
            "INSERT INTO events (created_at, level, message) VALUES (?, ?, ?)",
            (_now_iso(), level, message),
        )
        self._conn.commit()
