"""Reconcile journaled live orders against Bybit before using market signals."""

from datetime import UTC, datetime, timedelta
from decimal import ROUND_DOWN, ROUND_UP, Decimal


def positive(value):
    amount = Decimal(str(value))
    if not amount.is_finite() or amount <= 0:
        raise ValueError("Expected a finite positive exchange amount")
    return amount


def exits(price, tick, side, settings):
    direction = 1 if side == "Buy" else -1
    stop = price * (1 - direction * settings.stop_pct / 100)
    target = price * (1 + direction * settings.target_pct / 100)
    stop_round, target_round = (
        (ROUND_UP, ROUND_DOWN) if side == "Buy" else (ROUND_DOWN, ROUND_UP)
    )
    stop = (stop / tick).to_integral_value(rounding=stop_round) * tick
    target = (target / tick).to_integral_value(rounding=target_round) * tick
    if min((price - stop) * direction, (target - price) * direction, stop, target) <= 0:
        raise ValueError("Protection collapses on the exchange price grid")
    return stop, target


def reconcile(client, journal, settings, info):
    symbol = info["symbol"]
    active = journal.active()
    if active is None:
        if client.position(symbol) or client.has_open_orders(symbol):
            raise RuntimeError("Unowned position or outstanding order blocks entry")
        return None
    candle, saved_symbol, intent, phase = active
    if saved_symbol != symbol:
        raise RuntimeError("Execution symbol differs from journal")
    order = client.order_by_link(symbol, intent.link) if phase == "pending" else None
    if phase == "pending" and order is None:
        # Keep the original sample consumed even when a lost submission
        # can no longer be found. Never replay the market order.
        if (
            datetime.now(UTC) - datetime.fromisoformat(candle) >= timedelta(hours=1)
            and not client.has_open_orders(symbol)
            and client.position(symbol) is None
        ):
            journal.transition(candle, "closed")
            return "pending order absent; symbol flat; sample closed"
        raise RuntimeError("Pending order outcome unknown; entry remains blocked")
    if order and (
        order["orderLinkId"] != intent.link
        or order["symbol"] != symbol
        or order["side"] != intent.side
    ):
        raise RuntimeError("Exchange order differs from journal")
    position = client.position(symbol)
    if position is None:
        status = order["orderStatus"] if order else None
        if phase == "owned" or (
            status
            in {
                "Cancelled",
                "Rejected",
                "PartiallyFilledCanceled",
                "Deactivated",
            }
            and Decimal(order["cumExecQty"] or "0") == 0
        ):
            if client.has_open_orders(symbol):
                return "waiting for outstanding orders"
            journal.transition(candle, "closed")
            return "position flat"
        return "waiting for order or position visibility"
    if (
        position["symbol"] != symbol
        or position["side"] != intent.side
        or position["positionIdx"] != 0
        or positive(position["size"]) > intent.quantity
    ):
        raise RuntimeError("Position differs from journaled entry")
    if phase == "pending" and (
        order["orderStatus"]
        not in {"Filled", "PartiallyFilled", "PartiallyFilledCanceled", "Cancelled"}
        or positive(position["size"]) > Decimal(order["cumExecQty"])
    ):
        raise RuntimeError("Position has no matching confirmed fill")
    price = positive(position["avgPrice"])
    tick = positive(info["priceFilter"]["tickSize"])
    stop, target = exits(price, tick, intent.side, settings)
    distance = (price * settings.trailing_pct / 100 / tick).to_integral_value(
        rounding=ROUND_UP
    ) * tick
    trailing = Decimal(str(position.get("trailingStop") or "0"))
    client.set_protection(
        symbol,
        stop,
        target,
        trailing_distance=distance if trailing != distance else None,
    )
    if phase == "pending" and order["orderStatus"] in {
        "Filled",
        "PartiallyFilledCanceled",
        "Cancelled",
    }:
        journal.transition(candle, "owned")
    return "fill protected"
