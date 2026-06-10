"""Alpaca broker wrapper — returns JSON-serializable dicts/lists for AI agent tool calls."""

from __future__ import annotations

import math
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from enum import Enum
from typing import Any

from alpaca.common.enums import Sort
from alpaca.data.enums import DataFeed
from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.historical.news import NewsClient
from alpaca.data.historical.screener import ScreenerClient
from alpaca.data.requests import (
    MarketMoversRequest,
    MostActivesRequest,
    NewsRequest,
    StockBarsRequest,
    StockLatestTradeRequest,
)
from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
from alpaca.trading.client import TradingClient
from alpaca.trading.enums import (
    OrderClass,
    OrderSide,
    OrderType,
    QueryOrderStatus,
    TimeInForce,
)
from alpaca.trading.requests import (
    ClosePositionRequest,
    GetOrdersRequest,
    LimitOrderRequest,
    MarketOrderRequest,
    StopLimitOrderRequest,
    StopLossRequest,
    StopOrderRequest,
    TakeProfitRequest,
)

# ---------------------------------------------------------------------------
# Serialization helper
# ---------------------------------------------------------------------------

def _serialize(obj: Any) -> Any:
    """Recursively convert alpaca model objects to JSON-serializable primitives."""
    if obj is None:
        return None
    if isinstance(obj, bool):
        return obj
    if isinstance(obj, (int, float, str)):
        return obj
    if isinstance(obj, Decimal):
        return float(obj)
    if isinstance(obj, uuid.UUID):
        return str(obj)
    if isinstance(obj, datetime):
        return obj.isoformat()
    if isinstance(obj, Enum):
        return obj.value
    if isinstance(obj, dict):
        return {k: _serialize(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_serialize(item) for item in obj]
    # pydantic models (alpaca SDK models)
    if hasattr(obj, "model_dump"):
        return _serialize(obj.model_dump())
    # fallback
    return str(obj)


# ---------------------------------------------------------------------------
# Timeframe mapping
# ---------------------------------------------------------------------------

_TIMEFRAME_MAP: dict[str, TimeFrame] = {
    "1Day":  TimeFrame.Day,
    "1Hour": TimeFrame.Hour,
    "15Min": TimeFrame(amount=15, unit=TimeFrameUnit.Minute),
    "5Min":  TimeFrame(amount=5,  unit=TimeFrameUnit.Minute),
    "1Min":  TimeFrame.Minute,
}


# ---------------------------------------------------------------------------
# Broker client
# ---------------------------------------------------------------------------

class AlpacaBroker:
    """Thin wrapper around the alpaca-py SDK for use by AI agent tool calls."""

    def __init__(self, api_key: str, api_secret: str, paper: bool = False) -> None:
        self._trading = TradingClient(api_key, api_secret, paper=paper)
        self._data = StockHistoricalDataClient(api_key, api_secret)
        self._news = NewsClient(api_key, api_secret)
        self._screener = ScreenerClient(api_key, api_secret)

    # ------------------------------------------------------------------
    # Market / account state
    # ------------------------------------------------------------------

    def get_clock(self) -> dict:
        """Return market clock: is_open, next_open, next_close, timestamp."""
        clock = self._trading.get_clock()
        return {
            "is_open":    clock.is_open,
            "next_open":  clock.next_open.isoformat(),
            "next_close": clock.next_close.isoformat(),
            "timestamp":  clock.timestamp.isoformat(),
        }

    def get_account(self) -> dict:
        """Return key account fields."""
        a = self._trading.get_account()
        return {
            "id":                  str(a.id),
            "equity":              _serialize(a.equity),
            "cash":                _serialize(a.cash),
            "buying_power":        _serialize(a.buying_power),
            "portfolio_value":     _serialize(a.portfolio_value),
            "daytrade_count":      a.daytrade_count,
            "pattern_day_trader":  a.pattern_day_trader,
            "trading_blocked":     a.trading_blocked,
            "shorting_enabled":    a.shorting_enabled,
            "multiplier":          _serialize(a.multiplier),
            "regt_buying_power":   _serialize(a.regt_buying_power),
        }

    # ------------------------------------------------------------------
    # Positions / orders
    # ------------------------------------------------------------------

    def get_positions(self) -> list[dict]:
        """Return current open positions."""
        positions = self._trading.get_all_positions()
        result = []
        for p in positions:
            result.append({
                "symbol":            p.symbol,
                "qty":               _serialize(p.qty),
                "side":              _serialize(p.side),
                "avg_entry_price":   _serialize(p.avg_entry_price),
                "current_price":     _serialize(p.current_price),
                "market_value":      _serialize(p.market_value),
                "unrealized_pl":     _serialize(p.unrealized_pl),
                "unrealized_plpc":   _serialize(p.unrealized_plpc),
            })
        return result

    _ACTIVE_STATUSES = {
        "new", "accepted", "held", "pending_new", "partially_filled",
        "accepted_for_bidding", "pending_replace", "calculated",
    }

    def get_orders(self, status: str = "open") -> list[dict]:
        """Return orders filtered by status ('open' | 'closed' | 'all').

        'open' はブラケットの held 状態の損切りレッグも含めて平坦化して返す
        （素朴な open クエリでは held レッグが見えず、保護の有無を誤認するため）。
        """
        if status != "open":
            req = GetOrdersRequest(status=QueryOrderStatus(status), nested=True)
            return [_order_to_dict(o) for o in self._trading.get_orders(filter=req)]

        req = GetOrdersRequest(status=QueryOrderStatus.ALL, nested=True, limit=100)
        out: list[dict] = []
        for o in self._trading.get_orders(filter=req):
            candidates = [o] + list(o.legs or [])
            for c in candidates:
                if str(c.status.value) in self._ACTIVE_STATUSES:
                    d = _order_to_dict(c)
                    d.pop("legs", None)
                    if c is not o:
                        d["note"] = f"bracket leg of {o.symbol} entry order"
                    out.append(d)
        return out

    # ------------------------------------------------------------------
    # Market data
    # ------------------------------------------------------------------

    def get_market_data(
        self,
        symbol: str,
        timeframe: str = "1Day",
        limit: int = 60,
    ) -> dict:
        """Return OHLCV bars + latest price + technical indicators (1Day only)."""
        tf = _TIMEFRAME_MAP.get(timeframe)
        if tf is None:
            raise ValueError(f"Unsupported timeframe: {timeframe}. Choose from {list(_TIMEFRAME_MAP)}")

        # start を明示しないと当日分しか返らない。limit 本を確実にカバーする期間まで遡り、
        # sort=DESC + limit で「直近 limit 本」を取得して昇順に戻す。
        lookback_days = {
            "1Day": limit * 2 + 14,
            "1Hour": max(limit // 6, 1) + 7,
            "15Min": max(limit * 15 // 390, 1) + 5,
            "5Min": max(limit * 5 // 390, 1) + 5,
            "1Min": max(limit // 390, 1) + 5,
        }[timeframe]
        bars_req = StockBarsRequest(
            symbol_or_symbols=symbol,
            timeframe=tf,
            limit=limit,
            feed=DataFeed.IEX,
            sort=Sort.DESC,
            start=datetime.now(timezone.utc) - timedelta(days=lookback_days),
        )
        bars_resp = self._data.get_stock_bars(bars_req)
        bars_list = list(reversed(bars_resp.data.get(symbol, [])))
        bars = [
            {
                "t": b.timestamp.isoformat(),
                "o": float(b.open),
                "h": float(b.high),
                "l": float(b.low),
                "c": float(b.close),
                "v": float(b.volume),
            }
            for b in bars_list
        ]

        # Latest trade price
        latest_price: float | None = None
        try:
            trade_req = StockLatestTradeRequest(symbol_or_symbols=symbol, feed=DataFeed.IEX)
            trade_resp = self._data.get_stock_latest_trade(trade_req)
            trade = trade_resp.get(symbol)
            if trade:
                latest_price = float(trade.price)
        except Exception:
            pass

        indicators: dict | None = None
        if timeframe == "1Day":
            indicators = _calc_indicators(bars)

        return {
            "symbol":        symbol,
            "latest_price":  latest_price,
            "bars":          bars,
            "indicators":    indicators,
        }

    # ------------------------------------------------------------------
    # News
    # ------------------------------------------------------------------

    def get_news(self, symbols: list[str] | None = None, limit: int = 10) -> list[dict]:
        """Return recent news articles."""
        req = NewsRequest(symbols=",".join(symbols) if symbols else None, limit=limit)
        news_set = self._news.get_news(req)
        articles = news_set.data.get("news", []) if isinstance(news_set.data, dict) else []
        return [
            {
                "headline":   a.headline,
                "summary":    a.summary,
                "symbols":    a.symbols or [],
                "created_at": a.created_at.isoformat() if a.created_at else None,
                "url":        a.url,
                "source":     a.source,
            }
            for a in articles
        ]

    # ------------------------------------------------------------------
    # Screener
    # ------------------------------------------------------------------

    def screen_stocks(self, screen_type: str = "movers", top: int = 10) -> dict:
        """Screen stocks by 'movers' (gainers/losers) or 'most_actives'."""
        if screen_type == "movers":
            req = MarketMoversRequest(top=top)
            result = self._screener.get_market_movers(req)
            return {
                "gainers": [
                    {"symbol": m.symbol, "price": float(m.price), "change_pct": float(m.percent_change)}
                    for m in result.gainers
                ],
                "losers": [
                    {"symbol": m.symbol, "price": float(m.price), "change_pct": float(m.percent_change)}
                    for m in result.losers
                ],
            }
        elif screen_type == "most_actives":
            req = MostActivesRequest(top=top)
            result = self._screener.get_most_actives(req)
            return {
                "most_actives": [
                    {"symbol": s.symbol, "volume": float(s.volume)}
                    for s in result.most_actives
                ]
            }
        else:
            raise ValueError(f"Unknown screen_type: '{screen_type}'. Use 'movers' or 'most_actives'.")

    # ------------------------------------------------------------------
    # Order management
    # ------------------------------------------------------------------

    def place_order(
        self,
        symbol: str,
        side: str,
        qty: float | None = None,
        notional: float | None = None,
        order_type: str = "market",
        limit_price: float | None = None,
        stop_price: float | None = None,
        take_profit_price: float | None = None,
        stop_loss_price: float | None = None,
        time_in_force: str = "day",
        extended_hours: bool = False,
    ) -> dict:
        """Submit an order and return its dict representation."""
        if qty is None and notional is None:
            raise ValueError("Either 'qty' or 'notional' must be specified.")
        if qty is not None and notional is not None:
            raise ValueError("Specify either 'qty' or 'notional', not both.")

        has_tp = take_profit_price is not None
        has_sl = stop_loss_price is not None
        if (has_tp or has_sl) and not (has_tp and has_sl):
            raise ValueError("Both 'take_profit_price' and 'stop_loss_price' must be specified for bracket orders.")

        order_side = OrderSide(side)
        tif = TimeInForce(time_in_force)
        order_class = OrderClass.BRACKET if (has_tp and has_sl) else OrderClass.SIMPLE

        tp_req = TakeProfitRequest(limit_price=take_profit_price) if has_tp else None
        sl_req = StopLossRequest(stop_price=stop_loss_price) if has_sl else None

        common = dict(
            symbol=symbol,
            side=order_side,
            time_in_force=tif,
            extended_hours=extended_hours,
            order_class=order_class,
            take_profit=tp_req,
            stop_loss=sl_req,
        )
        if qty is not None:
            common["qty"] = qty
        else:
            common["notional"] = notional

        ot = OrderType(order_type)
        if ot == OrderType.MARKET:
            req = MarketOrderRequest(**common)
        elif ot == OrderType.LIMIT:
            req = LimitOrderRequest(**common, limit_price=limit_price)
        elif ot == OrderType.STOP:
            req = StopOrderRequest(**common, stop_price=stop_price)
        elif ot == OrderType.STOP_LIMIT:
            req = StopLimitOrderRequest(**common, limit_price=limit_price, stop_price=stop_price)
        else:
            raise ValueError(f"Unsupported order_type: '{order_type}'.")

        order = self._trading.submit_order(req)
        return _order_to_dict(order)

    def cancel_order(self, order_id: str) -> dict:
        """Cancel an order by ID."""
        self._trading.cancel_order_by_id(order_id)
        return {"cancelled": True, "order_id": order_id}

    def close_position(
        self,
        symbol: str,
        qty: float | None = None,
        percentage: float | None = None,
    ) -> dict:
        """Close a position fully or partially by qty / percentage."""
        close_opts: ClosePositionRequest | None = None
        if qty is not None or percentage is not None:
            close_opts = ClosePositionRequest(qty=qty, percentage=percentage)
        order = self._trading.close_position(symbol, close_options=close_opts)
        return _order_to_dict(order)

    def close_all_positions(self) -> list[dict]:
        """Cancel all open orders and close all positions (circuit-breaker)."""
        responses = self._trading.close_all_positions(cancel_orders=True)
        result = []
        for r in responses:
            result.append({
                "order_id": str(r.order_id) if r.order_id else None,
                "symbol":   r.symbol,
                "status":   r.status,
            })
        return result


# ---------------------------------------------------------------------------
# Private helpers
# ---------------------------------------------------------------------------

def _order_to_dict(order: Any) -> dict:
    """Convert an Order model to a flat serializable dict."""
    legs = None
    if order.legs:
        legs = [_order_to_dict(leg) for leg in order.legs]
    return {
        "id":               str(order.id),
        "symbol":           order.symbol,
        "side":             _serialize(order.side),
        "qty":              _serialize(order.qty),
        "notional":         _serialize(order.notional),
        "order_type":       _serialize(order.order_type),
        "limit_price":      _serialize(order.limit_price),
        "stop_price":       _serialize(order.stop_price),
        "status":           _serialize(order.status),
        "filled_qty":       _serialize(order.filled_qty),
        "filled_avg_price": _serialize(order.filled_avg_price),
        "submitted_at":     order.submitted_at.isoformat() if order.submitted_at else None,
        "legs":             legs,
    }


def _calc_indicators(bars: list[dict]) -> dict:
    """Compute technical indicators from OHLCV bar dicts using pure Python."""
    closes = [b["c"] for b in bars]
    volumes = [b["v"] for b in bars]
    n = len(closes)

    def sma(series: list[float], period: int) -> float | None:
        if len(series) < period:
            return None
        return sum(series[-period:]) / period

    def atr(bars_: list[dict], period: int = 14) -> float | None:
        if len(bars_) < period + 1:
            return None
        trs = []
        for i in range(1, len(bars_)):
            h = bars_[i]["h"]
            l = bars_[i]["l"]
            pc = bars_[i - 1]["c"]
            trs.append(max(h - l, abs(h - pc), abs(l - pc)))
        if len(trs) < period:
            return None
        return sum(trs[-period:]) / period

    gap_pct: float | None = None
    change_pct: float | None = None
    if n >= 2:
        prev_close = bars[-2]["c"]
        curr_open  = bars[-1]["o"]
        curr_close = bars[-1]["c"]
        if prev_close != 0:
            gap_pct    = (curr_open  - prev_close) / prev_close * 100
            change_pct = (curr_close - prev_close) / prev_close * 100

    return {
        "sma5":                       sma(closes, 5),
        "sma20":                      sma(closes, 20),
        "atr14":                      atr(bars),
        "avg_volume_20":              sma(volumes, 20),
        "gap_pct":                    gap_pct,
        "change_from_prev_close_pct": change_pct,
    }
