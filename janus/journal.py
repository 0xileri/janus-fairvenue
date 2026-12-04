"""Append-only SQLite journal (WAL), redacted. A failed write marks it unhealthy.

SENTINEL refuses new exposure while ``healthy`` is False. Nothing here ever stores
seeds, signatures, key material or signed envelopes.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterable

SECRET_KEYS = re.compile(r"seed|secret|private|signature|envelope|password|token|credential",
                         re.IGNORECASE)
LONG_HEX = re.compile(r"0x[0-9a-fA-F]{96,}|\b[0-9a-fA-F]{96,}\b")

SCHEMA = """
CREATE TABLE IF NOT EXISTS events(ts_ms INTEGER, kind TEXT, data TEXT);
CREATE TABLE IF NOT EXISTS market(ts_ms INTEGER, source TEXT, mark TEXT, bid TEXT, ask TEXT,
  ext_bid TEXT, ext_ask TEXT, response_age_s REAL, mark_age_s REAL, lp_refresh INTEGER);
CREATE TABLE IF NOT EXISTS requests(ts_ms INTEGER, kind TEXT, side TEXT, price TEXT,
  quantity TEXT, reduce_only INTEGER, lifetime_ms INTEGER, status TEXT, reason TEXT,
  rtt_ms INTEGER, order_id TEXT, why TEXT);
CREATE TABLE IF NOT EXISTS fills(fill_key TEXT PRIMARY KEY, order_id TEXT, at_ms INTEGER,
  side TEXT, role TEXT, kind TEXT, price TEXT, quantity TEXT, fee TEXT, settlement TEXT,
  fee_mode TEXT, seen_ms INTEGER);
CREATE TABLE IF NOT EXISTS markouts(fill_key TEXT, horizon_s INTEGER, mark TEXT, bps TEXT,
  PRIMARY KEY(fill_key, horizon_s));
CREATE TABLE IF NOT EXISTS equity(ts_ms INTEGER, equity TEXT, wallet TEXT, position TEXT,
  mark TEXT, realized TEXT, funding TEXT);
CREATE TABLE IF NOT EXISTS boundaries(hour_ms INTEGER PRIMARY KEY, sampled_ms INTEGER,
  equity TEXT, flow_since_prev TEXT);
CREATE TABLE IF NOT EXISTS flows(ts_ms INTEGER, amount TEXT, note TEXT);
CREATE TABLE IF NOT EXISTS quoting(ts_ms INTEGER, side TEXT, seconds REAL, at_top INTEGER);
CREATE TABLE IF NOT EXISTS trades(trade_id TEXT PRIMARY KEY, at_ms INTEGER, taker_side TEXT,
  price TEXT, quantity TEXT, seen_ms INTEGER, verdict TEXT, our_price TEXT, mark TEXT);
"""


def redact(value: Any) -> Any:
    """Drop secret-looking keys and long hex blobs (signatures, seeds). Order ids (64 hex) stay."""
    if isinstance(value, dict):
        return {key: ("[redacted]" if SECRET_KEYS.search(str(key)) else redact(item))
                for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(item) for item in value]
    if isinstance(value, str):
        return LONG_HEX.sub("[redacted-hex]", value)
    if isinstance(value, Decimal):
        return str(value)
    return value


def now_ms() -> int:
    return int(time.time() * 1000)


class Journal:
    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.healthy = True
        if str(path) != ":memory:":
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False)
        if str(path) != ":memory:":
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
            self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(SCHEMA)

    def _write(self, sql: str, args: Iterable[Any]) -> bool:
        try:
            self.db.execute(sql, tuple(args))
            return True
        except sqlite3.Error:
            self.healthy = False
            return False

    # Writers -----------------------------------------------------------------------

    def event(self, kind: str, **data: Any) -> bool:
        return self._write("INSERT INTO events VALUES(?,?,?)",
                           (now_ms(), kind, json.dumps(redact(data), default=str)))

    def market(self, ts_ms: int, source: str, mark: Any, bid: Any, ask: Any, ext_bid: Any,
               ext_ask: Any, response_age: float, mark_age: float | None, lp_refresh: bool) -> bool:
        return self._write("INSERT INTO market VALUES(?,?,?,?,?,?,?,?,?,?)",
                           (ts_ms, source, *(None if v is None else str(v)
                                             for v in (mark, bid, ask, ext_bid, ext_ask)),
                            response_age, mark_age, int(lp_refresh)))

    def request(self, kind: str, side: str | None, price: Any, quantity: Any, reduce_only: bool,
                lifetime_ms: int, status: str, reason: str | None, rtt_ms: int | None,
                order_id: str | None, why: str) -> bool:
        return self._write("INSERT INTO requests VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                           (now_ms(), kind, side, None if price is None else str(price),
                            None if quantity is None else str(quantity), int(reduce_only),
                            lifetime_ms, status, reason, rtt_ms, order_id, why))

    def fill(self, fill: Any, fee_mode: str | None) -> bool:
        """Insert a fill once. Returns True only for a fill not seen before."""
        try:
            cursor = self.db.execute(
                "INSERT OR IGNORE INTO fills VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (fill.key, fill.order_id, fill.at_ms, fill.side, fill.role, fill.kind,
                 str(fill.price), str(fill.quantity), str(fill.fee), fill.settlement,
                 fee_mode, now_ms()))
            return cursor.rowcount == 1
        except sqlite3.Error:
            self.healthy = False
            return False

    def markout(self, fill_key: str, horizon: int, mark: Decimal, bps: Decimal) -> bool:
        return self._write("INSERT OR IGNORE INTO markouts VALUES(?,?,?,?)",
                           (fill_key, horizon, str(mark), str(bps)))

    def equity(self, ts_ms: int, equity: Decimal, wallet: Decimal, position: Decimal,
               mark: Decimal | None, realized: Decimal, funding: Decimal) -> bool:
        return self._write("INSERT INTO equity VALUES(?,?,?,?,?,?,?)",
                           (ts_ms, str(equity), str(wallet), str(position),
                            None if mark is None else str(mark), str(realized), str(funding)))

    def boundary(self, hour_ms: int, sampled_ms: int, equity: Decimal, flow: Decimal) -> bool:
        return self._write("INSERT OR IGNORE INTO boundaries VALUES(?,?,?,?)",
                           (hour_ms, sampled_ms, str(equity), str(flow)))

    def flow(self, ts_ms: int, amount: Decimal, note: str) -> bool:
        return self._write("INSERT INTO flows VALUES(?,?,?)", (ts_ms, str(amount), note))

    def quoting(self, ts_ms: int, side: str, seconds: float, at_top: bool) -> bool:
        return self._write("INSERT INTO quoting VALUES(?,?,?,?)", (ts_ms, side, seconds, int(at_top)))

    def trade(self, trade: Any, seen_ms: int, verdict: str, our_price: Decimal | None,
              mark: Decimal | None) -> bool:
        """Insert a public print once. Returns True only for a print not seen before."""
        try:
            cursor = self.db.execute(
                "INSERT OR IGNORE INTO trades VALUES(?,?,?,?,?,?,?,?,?)",
                (trade.trade_id, trade.at_ms, trade.taker_side, str(trade.price),
                 str(trade.quantity), seen_ms, verdict,
                 None if our_price is None else str(our_price), None if mark is None else str(mark)))
            return cursor.rowcount == 1
        except sqlite3.Error:
            self.healthy = False
            return False

    # Readers ----------------------------------------------------------------------

    def rows(self, sql: str, args: Iterable[Any] = ()) -> list[tuple[Any, ...]]:
        return self.db.execute(sql, tuple(args)).fetchall()

    def boundaries(self, start_ms: int, end_ms: int) -> list[tuple[int, int, Decimal, Decimal]]:
        return [(h, s, Decimal(e), Decimal(f)) for h, s, e, f in self.rows(
            "SELECT hour_ms, sampled_ms, equity, flow_since_prev FROM boundaries "
            "WHERE hour_ms >= ? AND hour_ms <= ? ORDER BY hour_ms", (start_ms, end_ms))]

    def close(self) -> None:
        self.db.close()
