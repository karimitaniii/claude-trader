"""Broker layer. PAPER TRADING ONLY.

There is deliberately no way to construct a live client from this module: `paper=True` is
hard-coded and the account endpoint is checked. Keys come from environment variables
ALPACA_API_KEY / ALPACA_SECRET_KEY and are never logged or printed.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import date, timedelta
from functools import partial
from typing import Protocol

PAPER_URL_FRAGMENT = "paper-api.alpaca.markets"
REQUEST_TIMEOUT_SECONDS = 20  # without one a hung call blocks the run, past the closing cutoff
MAX_MINUTES_TO_CLOSE = 60  # earlier than this a day order fills at the day's price, not near the close
MIN_MINUTES_TO_CLOSE = 15  # later than this a partial fill may not complete before the close


@dataclass(frozen=True)
class OrderRequest:
    symbol: str
    qty: int                 # whole shares, > 0
    side: str                # "buy" | "sell"
    client_order_id: str     # repeats within a day; the runners limit re-runs, Alpaca's handling of repeats is untested


class Broker(Protocol):
    def account_number(self) -> str | None: ...
    def last_close_equity(self) -> float: ...
    def positions(self) -> dict[str, float]: ...
    def submit_market_order(self, order: OrderRequest) -> dict: ...
    def order(self, order_id: str) -> dict: ...
    def orders_since(self, iso_date: str) -> list[dict]: ...
    def can_submit_order(self, allow_early: bool = False) -> tuple[bool, str]: ...
    def previous_session(self, today: date) -> date | None: ...


class AlpacaPaperBroker:
    """Thin wrapper over alpaca-py's TradingClient, locked to the paper environment."""

    def __init__(self, key_env: str = "ALPACA_API_KEY", secret_env: str = "ALPACA_SECRET_KEY") -> None:
        """`key_env`/`secret_env` name the environment variables to read, so a second strategy can use a
        second paper account (the account holds the positions and equity, so strategies cannot share one)."""
        from alpaca.trading.client import TradingClient

        key, secret = os.environ.get(key_env), os.environ.get(secret_env)
        if not key or not secret:
            raise RuntimeError(f"set {key_env} and {secret_env} (paper account keys)")
        self._client = TradingClient(key, secret, paper=True)  # never change: paper only
        self._order_client = TradingClient(key, secret, paper=True)  # sends orders only; paper only too
        for client in (self._client, self._order_client):
            url = getattr(client, "_base_url", "")
            base = str(getattr(url, "value", url))
            if PAPER_URL_FRAGMENT not in base:
                raise RuntimeError(f"refusing to trade: client is not pointed at the paper endpoint ({base!r})")
            # shortcut: alpaca-py takes neither setting as an argument, so both are set on private attributes;
            # tests/test_broker.py checks them against the installed SDK, run it before upgrading.
            client._session.request = partial(client._session.request, timeout=REQUEST_TIMEOUT_SECONDS)
        # Never resend an order: after a 504 it may already be accepted, and a resend after a 429 skips the
        # runner's date and cutoff checks.
        self._order_client._retry_codes = []

    def account_number(self) -> str:
        return str(self._client.get_account().account_number)

    def last_close_equity(self) -> float:
        # Account equity as of the previous close: the same quantity the backtest kill switch uses.
        return float(self._client.get_account().last_equity)

    def positions(self) -> dict[str, float]:
        return {p.symbol: float(p.qty) for p in self._client.get_all_positions()}

    def submit_market_order(self, order: OrderRequest) -> dict:
        from alpaca.trading.enums import OrderSide, TimeInForce
        from alpaca.trading.requests import MarketOrderRequest

        req = MarketOrderRequest(
            symbol=order.symbol,
            qty=order.qty,
            side=OrderSide.BUY if order.side == "buy" else OrderSide.SELL,
            # DAY, not CLS: the paper simulator filled 1 of 8 CLS orders on 2026-12-01 (see RUNBOOK.md). A day order
            # fills at once, so `can_submit_order` keeps it near the close, where the backtest assumes the fill.
            time_in_force=TimeInForce.DAY,
            client_order_id=order.client_order_id,
        )
        return _order_dict(self._order_client.submit_order(req))

    def order(self, order_id: str) -> dict:
        """One order by Alpaca's id (client_order_ids repeat within a day)."""
        return _order_dict(self._client.get_order_by_id(order_id))

    def can_submit_order(self, allow_early: bool = False) -> tuple[bool, str]:
        """Orders go out only while the market is open, from 60 down to 15 minutes before the close.
        `allow_early` drops the 60-minute bound, for a kill-switch liquidation that must not wait for the afternoon."""
        clock = self._client.get_clock()
        if not clock.is_open:
            return False, f"market closed; next open {clock.next_open}"
        minutes_left = (clock.next_close - clock.timestamp).total_seconds() / 60
        if minutes_left > MAX_MINUTES_TO_CLOSE and not allow_early:
            return False, f"{minutes_left:.1f} min to close: too early, a day order would fill far from the close"
        if minutes_left < MIN_MINUTES_TO_CLOSE:
            return False, f"only {minutes_left:.1f} min to close: too late for the order to fill"
        return True, f"{minutes_left:.0f} min to close"

    def previous_session(self, today: date) -> date | None:
        """Last trading day before `today` on the exchange calendar."""
        from alpaca.trading.requests import GetCalendarRequest

        days = self._client.get_calendar(GetCalendarRequest(start=today - timedelta(days=14), end=today))
        return max((d.date for d in days if d.date < today), default=None)

    def orders_since(self, iso_date: str) -> list[dict]:
        from datetime import datetime

        from alpaca.trading.enums import QueryOrderStatus
        from alpaca.trading.requests import GetOrdersRequest

        req = GetOrdersRequest(status=QueryOrderStatus.ALL, after=datetime.fromisoformat(iso_date), limit=500)
        return [_order_dict(o) for o in self._client.get_orders(req)]


def _order_dict(o) -> dict:
    return {
        "id": str(o.id),
        "client_order_id": o.client_order_id,
        "symbol": o.symbol,
        "side": str(getattr(o.side, "value", o.side)),
        "qty": float(o.qty or 0),
        "status": str(getattr(o.status, "value", o.status)),
        "filled_qty": float(o.filled_qty or 0),
        "filled_avg_price": float(o.filled_avg_price) if o.filled_avg_price else None,
    }


class PaperSimBroker:
    """Offline stand-in for dry runs and tests: holds positions in memory. Nothing really fills (positions never
    change), but a looked-up order reads as filled."""

    def __init__(self, equity: float = 100_000.0, positions: dict[str, float] | None = None,
                 account: str | None = None) -> None:
        self._equity, self._positions, self.submitted = equity, dict(positions or {}), []
        self._account = account

    def account_number(self) -> str | None:
        return self._account  # None: purely simulated, so there is no account to verify

    def last_close_equity(self) -> float:
        return self._equity

    def positions(self) -> dict[str, float]:
        return dict(self._positions)

    def submit_market_order(self, order: OrderRequest) -> dict:
        self.submitted.append(order)
        return {"id": str(len(self.submitted) - 1), "client_order_id": order.client_order_id, "symbol": order.symbol,
                "side": order.side, "qty": order.qty, "status": "simulated"}

    def order(self, order_id: str) -> dict:
        o = self.submitted[int(order_id)]
        return {"id": order_id, "client_order_id": o.client_order_id, "symbol": o.symbol, "side": o.side,
                "qty": o.qty, "status": "filled", "filled_qty": o.qty}

    def orders_since(self, iso_date: str) -> list[dict]:
        return []

    def can_submit_order(self, allow_early: bool = False) -> tuple[bool, str]:
        return True, "offline simulation"

    def previous_session(self, today: date) -> date | None:
        return None  # no exchange calendar offline
