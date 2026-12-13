from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from poopreal.cli import OrderSettings, trade_cycle
from poopreal.client import BybitLiveClient, OrderPermissionDenied
from poopreal.journal import trading_journal
from poopreal.signals import Signals


class LiveRecoveryTest(TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.settings = OrderSettings(
            Decimal(1), Decimal(2), capital_cap=Decimal(2000), trailing_pct=Decimal("0.5")
        )
        self.client = Mock()
        self.client.linear_perpetual.return_value = {
            "symbol": "BTCPERP",
            "priceFilter": {"tickSize": "0.1"},
            "lotSizeFilter": {"minOrderQty": "0.001", "qtyStep": "0.001"},
        }
        self.client.position.return_value = None
        self.client.has_open_orders.return_value = False
        self.client.order_by_link.return_value = None
        self.client.last_price.return_value = Decimal(100000)
        self.client.wallet_balance.return_value = Decimal(2000)
        now = datetime.now(UTC)
        self.signal = self.enterContext(
            patch("poopreal.cli.snapshot", return_value=Signals(now, now, 70, 65, 1))
        )

    def cycle(self):
        with trading_journal(self.directory, "configuration") as journal:
            return trade_cycle(self.client, self.settings, journal, None)

    def test_doge_execution_uses_shared_btc_signal(self):
        self.settings = OrderSettings(Decimal(1), Decimal(2), capital_cap=Decimal(2000), execution_pair="DOGEUSDT")
        self.client.linear_perpetual.return_value["symbol"] = "DOGEUSDT"
        self.cycle()
        self.signal.assert_called_once_with(None)
        self.client.linear_perpetual.assert_called_once_with("DOGEUSDT")
        self.client.last_price.assert_called_once_with("DOGEUSDT")
        self.assertEqual(self.client.tunnel_market_order.call_args.kwargs["symbol"], "DOGEUSDT")

    def test_explicit_permission_denial_consumes_sample_and_releases_pending_intent(self):
        client = BybitLiveClient("test", "test")
        self.client.tunnel_market_order.side_effect = client.tunnel_market_order
        response = {"retCode": 10005, "retMsg": "Permission denied"}
        with patch("poopreal.client.open_http"), patch("poopreal.client._decode_response", return_value=response):
            with self.assertRaisesRegex(OrderPermissionDenied, "10005"):
                self.cycle()
        with trading_journal(self.directory, "configuration") as journal:
            self.assertIsNone(journal.active())
            self.assertFalse(journal.entered())
            self.assertTrue(journal.processed(self.signal.return_value.sample.isoformat()))
        self.cycle()
        self.client.tunnel_market_order.assert_called_once()

    def test_lost_response_restart_partial_fill_and_repair(self):
        self.client.tunnel_market_order.side_effect = TimeoutError("lost reply")
        with self.assertRaises(TimeoutError):
            self.cycle()
        with self.assertRaisesRegex(RuntimeError, "unknown"):
            self.cycle()
        intent = self.client.tunnel_market_order.call_args.args[0]
        order = {
            "orderLinkId": intent.link,
            "symbol": "BTCPERP",
            "side": "Buy",
            "orderStatus": "Filled",
            "cumExecQty": "0.009",
        }
        self.client.order_by_link.return_value = order
        self.assertIn("visibility", self.cycle()["status"])
        order.update(orderStatus="PartiallyFilled", cumExecQty="0.004")
        position = {
            "symbol": "BTCPERP",
            "size": "0.004",
            "avgPrice": "101001",
            "side": "Buy",
            "leverage": "5",
            "positionIdx": 0,
        }
        self.client.position.return_value = position
        self.assertEqual(self.cycle()["status"], "fill protected")
        self.client.set_protection.assert_called_with(
            "BTCPERP",
            Decimal("99991.0"),
            Decimal("103021.0"),
            trailing_distance=Decimal("505.1"),
        )
        order.update(orderStatus="Filled", cumExecQty="0.009")
        position.update(size="0.009", avgPrice="102000")
        self.client.set_protection.side_effect = RuntimeError("unavailable")
        with self.assertRaisesRegex(RuntimeError, "unavailable"):
            self.cycle()
        self.client.set_protection.side_effect = None
        self.cycle()
        with trading_journal(self.directory, "configuration") as journal:
            self.assertEqual(journal.active()[-1], "owned")
        self.cycle()
        self.client.set_protection.assert_called_with(
            "BTCPERP", Decimal(100980), Decimal(104040), trailing_distance=Decimal(510)
        )
        self.signal.assert_called_once()
        self.client.position.return_value = None
        self.assertEqual(self.cycle()["status"], "position flat")
        self.cycle()
        self.client.tunnel_market_order.assert_called_once()

    def test_missing_old_order_closes_only_when_flat_and_never_replays(self):
        self.cycle()
        future = datetime.now(UTC) + timedelta(hours=2)
        with patch("poopreal.protection.datetime", wraps=datetime) as clock:
            clock.now.return_value = future
            self.client.has_open_orders.return_value = True
            with self.assertRaisesRegex(RuntimeError, "unknown"):
                self.cycle()
            self.client.has_open_orders.return_value = False
            self.client.position.return_value = {"size": "0.001"}
            with self.assertRaisesRegex(RuntimeError, "unknown"):
                self.cycle()
            self.client.position.return_value = None
            self.assertIn("sample closed", self.cycle()["status"])
            self.cycle()
            self.client.tunnel_market_order.assert_called_once()

    def test_foreign_position_and_orders_block_market_data_and_writes(self):
        self.client.position.return_value = {"size": "1"}
        with self.assertRaisesRegex(RuntimeError, "Unowned"):
            self.cycle()
        self.client.position.return_value = None
        self.client.has_open_orders.return_value = True
        with self.assertRaisesRegex(RuntimeError, "outstanding"):
            self.cycle()
        self.signal.assert_not_called()
        self.client.set_protection.assert_not_called()
        self.client.tunnel_market_order.assert_not_called()

    def test_mismatch_and_cancel(self):
        self.cycle()
        entry = self.client.tunnel_market_order.call_args.args[0]
        self.client.order_by_link.return_value = {
            "symbol": "BTCPERP",
            "orderLinkId": entry.link,
            "side": "Buy",
            "orderStatus": "Filled",
            "cumExecQty": "0.009",
        }
        self.client.position.return_value = {
            "symbol": "BTCPERP",
            "side": "Sell",
            "positionIdx": 0,
            "leverage": "1",
            "size": "0.009",
        }
        with self.assertRaisesRegex(RuntimeError, "differs"):
            self.cycle()
        self.client.set_protection.assert_not_called()
        self.client.order_by_link.return_value.update(
            orderStatus="Cancelled", cumExecQty="0"
        )
        self.client.position.return_value = None
        self.assertEqual(self.cycle()["status"], "position flat")
        self.cycle()
        self.client.tunnel_market_order.assert_called_once()

    def test_lock_and_configuration_mismatch(self):
        with (
            trading_journal(self.directory, "configuration"),
            self.assertRaisesRegex(RuntimeError, "instance lock"),
        ):
            self.cycle()
        with (
            self.assertRaisesRegex(ValueError, "settings differ"),
            trading_journal(self.directory, "other configuration"),
        ):
            self.fail("unexpected new journal")
