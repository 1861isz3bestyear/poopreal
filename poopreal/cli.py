"""Observe the oscillators or execute protected live orders."""

import argparse
import fcntl
import hashlib
import json
import os
import sqlite3
import time
from contextlib import ExitStack
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_DOWN, Decimal
from pathlib import Path

import requests

from .client import BybitLiveClient, OrderPermissionDenied, PendingEntry
from .journal import trading_journal
from .protection import exits, positive, reconcile
from .signals import ConfirmationRule, Signals, snapshot


DEFAULT_PAIR = "DOGEUSDT"


@dataclass(frozen=True)
class OrderSettings:
    stop_pct: Decimal
    target_pct: Decimal
    # Retained in the settings fingerprint to reopen pre-upgrade journals.
    capital_cap: Decimal = Decimal(10000)
    minimum_notional: Decimal = Decimal(5)

    execution_pair: str = DEFAULT_PAIR

    trailing_pct: Decimal = Decimal(0)
    allow_reentry: bool = True
    allowed_side: str = "Both"

    def allocation(self, client):
        balance = client.wallet_balance(self.execution_pair[-4:])
        if not balance.is_finite() or balance <= 0:
            raise ValueError(f"No positive {self.execution_pair[-4:]} wallet balance")
        return balance * Decimal("0.45")

    @classmethod
    def load(cls, pair=None):
        values = [
            Decimal(os.environ[name])
            for name in ("POOPEC_STOP_PCT", "POOPEC_TARGET_PCT")
        ]
        if not all(v.is_finite() and v > 0 for v in values) or max(values) >= 100:
            raise ValueError("Use positive exit percentages below 100")
        pair = pair or os.getenv("POOPEC_EXECUTION_PAIR", DEFAULT_PAIR).strip().upper()
        cap = Decimal(os.getenv(f"POOPEC_INITIAL_{pair[-4:]}", os.getenv("POOPEC_INITIAL_CAPITAL", "10000")))
        minimum = Decimal(os.getenv("POOPEC_MINIMUM_ORDER_SIZE", "5"))
        if not all(v.is_finite() and v > 0 for v in (cap, minimum)):
            raise ValueError(
                "Capital and minimum order size must be positive settlement-currency amounts"
            )
        if pair not in {"BTCUSDC", "BTCUSDT", "DOGEUSDT", "DOGEUSDC"}:
            raise ValueError("POOPEC_EXECUTION_PAIR must be BTCUSDC, BTCUSDT, DOGEUSDT or DOGEUSDC")
        trailing = Decimal(os.getenv("POOPEC_TRAILING_STOP_PCT", "0"))
        reentry = os.getenv("POOPEC_ALLOW_IMMEDIATE_REENTRY", "true").lower()
        allowed_side = os.getenv("POOPEC_OPEN_POSITION_SIDE", "Both")
        if not trailing.is_finite() or not 0 <= trailing < 100:
            raise ValueError(
                "Trailing stop must be between zero and 100 percent, exclusive of 100"
            )
        if reentry not in {"true", "false"} or allowed_side not in {
            "Long",
            "Short",
            "Both",
        }:
            raise ValueError("Invalid reentry or position side setting")
        return cls(
            *values,
            trailing_pct=trailing,
            allow_reentry=reentry == "true",
            allowed_side=allowed_side,
            capital_cap=cap,
            minimum_notional=minimum,
            execution_pair=pair,
        )


def execute(client, signals, settings, journal, info, rule=None):
    rule = rule or pair_rule(settings.execution_pair)
    candle = signals.sample.isoformat()
    symbol = info["symbol"]
    if journal.processed(candle):
        return None
    side = signals.side(datetime.now(UTC), rule)
    if not side or settings.allowed_side not in {
        "Both",
        "Long" if side == "Buy" else "Short",
    }:
        return None
    prefix = {"BTCUSDT": "poopreal", "BTCUSDC": "poopreal-usdc", "DOGEUSDT": "poopreal-doge", "DOGEUSDC": "poopreal-doge-usdc"}[settings.execution_pair]
    link = f"{prefix}-{int(signals.sample.timestamp())}"
    if client.order_by_link(symbol, link):
        journal.record(candle, signals, symbol)
        return None
    lot = info["lotSizeFilter"]
    price = positive(client.last_price(symbol))
    allocation = settings.allocation(client)
    step = positive(lot["qtyStep"])
    qty = (allocation / price / step).to_integral_value(rounding=ROUND_DOWN) * step
    if (
        qty < Decimal(lot["minOrderQty"])
        or ("maxMktOrderQty" in lot and qty > Decimal(lot["maxMktOrderQty"]))
        or qty * price
        < max(settings.minimum_notional, Decimal(lot.get("minNotionalValue", "0.01")))
    ):
        raise ValueError(
            "Deposit-based order size is outside configured or exchange limits"
        )
    stop, target = exits(
        price, positive(info["priceFilter"]["tickSize"]), side, settings
    )
    if client.position(symbol) or client.has_open_orders(symbol):
        raise RuntimeError("Position or outstanding order blocks entry")
    if signals.side(datetime.now(UTC), rule) != side:
        return None
    entry = PendingEntry(side=side, quantity=qty, stop=stop, target=target, link=link)
    journal.record(candle, signals, symbol, entry)
    try:
        return client.tunnel_market_order(entry, symbol=symbol)
    except OrderPermissionDenied:
        journal.transition(candle, "skipped")
        raise


def trade_cycle(client, settings, journal, session, rule=None, shared=None):
    rule = rule or pair_rule(settings.execution_pair)
    info = client.linear_perpetual(settings.execution_pair)
    status = reconcile(client, journal, settings, info)
    if status:
        return {"status": status}
    if not settings.allow_reentry and journal.entered():
        return {"status": "reentry disabled"}
    signals = cached_snapshot(shared, session) if shared else snapshot(session)
    order_id = execute(client, signals, settings, journal, info, rule)
    return asdict(signals) | {
        "side": signals.side(datetime.now(UTC), rule),
        "order_id": order_id,
    }


def pair_rule(pair):
    return ConfirmationRule.FLOW if pair.endswith("USDT") else ConfirmationRule.EITHER


def read_snapshot(path):
    data = json.loads(path.read_text())
    for key in ("sample", "book_time"):
        data[key] = datetime.fromisoformat(data[key])
    return Signals(**data)


def publish_snapshot(path, signals):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(asdict(signals), default=str))
    temporary.replace(path)


def cached_snapshot(path, session):
    # Reuse fresh BTC observations during the active position polling loop.
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        now = datetime.now(UTC)
        try:
            age = now.timestamp() - path.stat().st_mtime
            if 0 <= age < 30:
                signals = read_snapshot(path)
                if signals.sample <= now < signals.sample + timedelta(minutes=5):
                    return signals
        except FileNotFoundError:
            pass
        signals = snapshot(session)
        publish_snapshot(path, signals)
        return signals


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["observe", "account", "trade"])
    parser.add_argument("--loop", action="store_true", help="repeat every 30 seconds")
    parser.add_argument("--pair", choices=("BTCUSDT", "DOGEUSDT", "BTCUSDC", "DOGEUSDC"))
    args = parser.parse_args()
    pair = args.pair or os.getenv("POOPEC_EXECUTION_PAIR", DEFAULT_PAIR).strip().upper()
    if pair not in {"BTCUSDT", "BTCUSDC", "DOGEUSDT", "DOGEUSDC"}:
        parser.error("Choose one supported execution pair")
    rule = pair_rule(pair)
    with ExitStack() as stack:
        session = stack.enter_context(requests.Session())
        if args.command in {"account", "trade"}:
            client = BybitLiveClient(
                os.environ["BYBIT_API_KEY"], os.environ["BYBIT_API_SECRET"]
            )
            if args.command == "account":
                symbol = client.linear_perpetual(pair)["symbol"]
                print(json.dumps({"pair": pair, "symbol": symbol, "settlement": pair[-4:],
                                  "wallet_balance": str(client.wallet_balance(pair[-4:])),
                                  "position_open": bool(client.position(symbol)),
                                  "orders_open": client.has_open_orders(symbol)}))
                return
            settings = OrderSettings.load(pair)
            fingerprint = hashlib.sha256(
                json.dumps(
                    [client.api_key, asdict(settings)], sort_keys=True, default=str
                ).encode()
            ).hexdigest()
            directory = (
                Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
                / "poopreal"
            )
            journal = stack.enter_context(trading_journal(directory, fingerprint))
        while True:
            delay = 30
            try:
                if args.command == "trade":
                    record = trade_cycle(client, settings, journal, session, rule, directory / "snapshot.json")
                    if journal.active():
                        delay = 2
                else:
                    signals = snapshot(session)
                    record = asdict(signals) | {"side": signals.side(datetime.now(UTC), rule)}
            except (
                RuntimeError,
                ValueError,
                TypeError,
                KeyError,
                ArithmeticError,
                OSError,
                sqlite3.Error,
                requests.RequestException,
            ) as exc:
                if not args.loop:
                    raise
                record = {"status": "paused", "reason": str(exc)}
                delay = 2 if args.command == "trade" else 30
            record["pair"] = pair
            print(json.dumps(record, default=str), flush=True)
            if not args.loop:
                return
            time.sleep(delay)
