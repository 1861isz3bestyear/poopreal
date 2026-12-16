import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest import TestCase
from unittest.mock import Mock, patch

from poopreal.bitget import Growth
from poopreal.cli import OrderSettings, execute
from poopreal.client import BybitLiveClient
from poopreal.journal import Journal
from poopreal.signals import margin_reading, Signals, snapshot


class OscillatorTest(TestCase):
    def test_public_inputs_and_missing_hour(self):
        now = datetime.now(UTC)
        hour = now.replace(minute=0, second=0, microsecond=0)
        sample = now.replace(minute=now.minute // 5 * 5, second=0, microsecond=0)

        def row(at, low):
            return [
                str(int(at.timestamp() * 1000)),
                str(low),
                "110",
                str(low),
                "105",
                "1",
                "1",
            ]

        hourly = [row(hour - timedelta(hours=i), 100) for i in range(1, 6)]
        book = {
            "s": "BTCUSDT",
            "ts": int(now.timestamp() * 1000),
            "b": [["99", "4"]],
            "a": [["100", "1"]],
        }

        def response(url, *, params, timeout):
            self.assertEqual(params["symbol"], "BTCUSDT")
            result = (
                book
                if "orderbook" in url
                else {
                    "list": hourly if params["interval"] == "60" else [row(sample, 99)]
                }
            )
            return Mock(json=lambda: {"retCode": 0, "result": result})

        session = Mock()
        session.get.side_effect = response
        points = tuple(
            Growth(timestamp=hour - timedelta(hours=i), growth=2)
            for i in reversed(range(14))
        )
        with TemporaryDirectory() as directory, patch("poopreal.signals.fetch_growth", return_value=points) as growth:
            root = Path(directory)
            signals = snapshot(session, root)
            growth.assert_called_once_with("BTC", period="24h")
            self.assertEqual(signals.loan, 100)
            self.assertAlmostEqual(signals.bid_share, 39600 / 496)
            self.assertEqual(signals.side(datetime.now(UTC)), "Buy")
            self.assertEqual(signals.retest, 2)
            self.assertEqual(margin_reading(points, now + timedelta(minutes=11), root)[1], signals.loan_time)
            growth.side_effect = TimeoutError("Bitget unavailable")
            book["ts"] -= 11000
            with patch("poopreal.signals.load_retest_history", side_effect=ValueError("invalid kline")):
                missing_book = snapshot(session, root)
                self.assertIsNone(missing_book.book_time)
                self.assertEqual(missing_book.loan_time, signals.loan_time)
                self.assertEqual(missing_book.side(datetime.now(UTC)), "Buy")

    def test_protected_sell_and_duplicate(self):
        now = datetime.now(UTC)
        signals = Signals(now, now, 40, 40, -1)
        client = Mock()
        client.position.return_value = None
        client.has_open_orders.return_value = False
        client.order_by_link.return_value = None
        client.last_price.return_value = Decimal(100000)
        client.linear_perpetual.return_value = {
            "symbol": "BTCPERP",
            "priceFilter": {"tickSize": "0.1"},
            "lotSizeFilter": {
                "minOrderQty": "0.001",
                "maxMktOrderQty": "10",
                "qtyStep": "0.001",
                "minNotionalValue": "5",
            },
        }
        settings = OrderSettings(Decimal(1), Decimal(2), capital_cap=Decimal(1000), execution_pair="BTCUSDC")
        client.wallet_balance.return_value = Decimal(999)

        def fresh_journal():
            db = sqlite3.connect(":memory:")
            self.addCleanup(db.close)
            return Journal(db, "test")

        journal = fresh_journal()
        info = client.linear_perpetual.return_value
        neutral = Signals(now, now, 50, 50, -1)
        self.assertIsNone(execute(client, neutral, settings, journal, info))
        client.tunnel_market_order.assert_not_called()
        execute(client, signals, settings, journal, info)
        self.assertIsNone(execute(client, signals, settings, journal, info))
        client.tunnel_market_order.assert_called_once()
        entry = client.tunnel_market_order.call_args.args[0]
        self.assertEqual(
            (entry.side, entry.stop, entry.target), ("Sell", 101000, 98000)
        )
        for method in (
            client.position,
            client.has_open_orders,
            client.last_price,
        ):
            method.assert_called_once_with("BTCPERP")
        self.assertEqual(client.order_by_link.call_args.args[0], "BTCPERP")
        self.assertEqual(
            client.tunnel_market_order.call_args.kwargs["symbol"], "BTCPERP"
        )
        self.assertEqual(entry.quantity, Decimal("0.008"))
        client.wallet_balance.assert_called_once_with("USDC")
        client.wallet_balance.return_value = Decimal(20000)
        execute(
            client,
            signals,
            settings,
            fresh_journal(),
            info,
        )
        self.assertEqual(
            client.tunnel_market_order.call_args.args[0].quantity, Decimal("0.180")
        )
        client.tunnel_market_order.reset_mock()
        client.wallet_balance.return_value = Decimal(10)
        with self.assertRaisesRegex(ValueError, "Deposit-based"):
            execute(
                client,
                signals,
                settings,
                fresh_journal(),
                info,
            )
        client.order_by_link.return_value = {"orderId": "accepted"}
        self.assertIsNone(
            execute(
                client,
                signals,
                settings,
                fresh_journal(),
                info,
            )
        )
        client.tunnel_market_order.assert_not_called()

    def test_book_freshness_boundary(self):
        now = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)
        for age, expected in ((600, "Buy"), (600.001, None), (-0.001, None)):
            receipt = now - timedelta(seconds=age)
            with self.subTest(age=age):
                self.assertEqual(Signals(now, receipt, None, 70, 2).side(now), expected)
                self.assertEqual(Signals(now, None, 70, None, 2, receipt).side(now), expected)

    def test_total_settlement_wallet_includes_committed_funds(self):
        client = BybitLiveClient("", "")
        balances = {"list": [{"totalAvailableBalance": "75", "coin": [
            {"coin": "USDT", "walletBalance": "8000"},
            {"coin": "USDC", "walletBalance": "1200", "locked": "500", "equity": "1250"},
        ]}]}
        settings = OrderSettings(Decimal(1), Decimal(2), execution_pair="DOGEUSDC")
        with patch.object(client, "_request", return_value=balances) as request:
            self.assertEqual(settings.allocation(client), Decimal(1080))
            request.assert_called_once_with("GET", "/v5/account/wallet-balance",
                                            {"accountType": "UNIFIED", "coin": "USDC"})

    def test_execution_pair_config_and_contract_selection(self):
        client = BybitLiveClient("", "")
        rows = [
            {
                "symbol": symbol,
                "baseCoin": "BTC",
                "quoteCoin": coin,
                "settleCoin": coin,
                "contractType": "LinearPerpetual",
                "status": "Trading",
            }
            for symbol, coin in (("BTCPERP", "USDC"), ("BTCUSDT", "USDT"))
        ]
        rows.append(rows[0] | {"symbol": "dated", "contractType": "LinearFutures"})
        rows.append(rows[1] | {"symbol": "DOGEUSDT", "baseCoin": "DOGE"})
        rows.append(rows[0] | {"symbol": "DOGEPERP", "baseCoin": "DOGE"})
        for pair, expected in (("DOGEUSDC", "DOGEPERP"), ("BTCUSDC", "BTCPERP"), ("BTCUSDT", "BTCUSDT"), ("DOGEUSDT", "DOGEUSDT")):
            with patch.dict(
                "os.environ",
                {
                    "POOPEC_EXECUTION_PAIR": pair,
                    "POOPEC_STOP_PCT": "1",
                    "POOPEC_TARGET_PCT": "2",
                },
                clear=True,
            ):
                settings = OrderSettings.load()
            with patch.object(client, "_request", return_value={"list": rows}):
                self.assertEqual(
                    client.linear_perpetual(settings.execution_pair)["symbol"], expected
                )

    def test_four_pairs_read_one_snapshot_and_size_by_settlement(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from poopreal.cli import publish_snapshot, trade_cycle

        directory = Path(self.enterContext(TemporaryDirectory()))
        shared = directory / "snapshot.json"
        now = datetime.now(UTC)
        client = Mock()
        client.position.return_value = None
        client.has_open_orders.return_value = False
        client.order_by_link.return_value = None
        client.wallet_balance.side_effect = {"USDT": Decimal(3000), "USDC": Decimal(4000)}.__getitem__
        client.last_price.return_value = Decimal(1)
        client.linear_perpetual.side_effect = lambda pair: {
            "symbol": pair,
            "priceFilter": {"tickSize": "0.001"},
            "lotSizeFilter": {"minOrderQty": "1", "qtyStep": "1"},
        }
        scenarios = (
            (None, 60, 0, "Buy"),
            (None, 40, -1, "Sell"),
            (None, 60, 1, "Buy"),
            (None, 40, 1, "Sell"),
            (None, 50, 1, None),
            (70, 50, 0, "Buy"),
            (50, 30, -1, "Sell"),
            (30, 70, 1, None),
            (70, 30, -1, None),
            (65, 75, -1, "Buy"),
            (65, 75, 1, "Buy"),
            (50, 50, 1, None),
        )
        with patch("poopreal.cli.snapshot") as collect:
            for loan, book, retest, expected in scenarios:
                publish_snapshot(shared, Signals(now, now, loan, book, retest, now))
                for pair in ("BTCUSDT", "DOGEUSDT", "BTCUSDC", "DOGEUSDC"):
                    with self.subTest(pair=pair, loan=loan, book=book, retest=retest):
                        with patch.dict("os.environ", {
                            "POOPEC_STOP_PCT": "1", "POOPEC_TARGET_PCT": "2",
                            "POOPEC_INITIAL_USDT": "1000", "POOPEC_INITIAL_USDC": "2000",
                        }):
                            settings = OrderSettings.load(pair)
                        db = sqlite3.connect(":memory:")
                        self.addCleanup(db.close)
                        client.tunnel_market_order.reset_mock()
                        record = trade_cycle(client, settings, Journal(db, pair), None, shared=shared)
                        self.assertEqual(record["side"], expected)
                        if expected:
                            entry = client.tunnel_market_order.call_args.args[0]
                            self.assertEqual(entry.quantity, 2700 if pair.endswith("USDT") else 3600)
                            client.wallet_balance.assert_called_with(pair[-4:])
                        else:
                            client.tunnel_market_order.assert_not_called()
            collect.assert_not_called()
