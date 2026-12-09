"""Tests de l'exécuteur MetaTrader 5 et du momentum absolu.

Un faux module MT5 en mémoire remplace le terminal : aucun ordre réel n'est envoyé.
"""
from datetime import date, datetime, time, timedelta, timezone as dt_timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from django.test import TestCase, override_settings

from portfolio.models import Portfolio, Position, Trade
from trading.forms import PortfolioForm
from trading.models import MomentumScore, PriceData, Stock, TradingSignal
from trading.services.mt5_client import Mt5Executor
from trading.services.strategy_engine import MomentumTradingStrategy

MT5_SETTINGS = dict(
    MT5_LOGIN="111",
    MT5_PASSWORD="secret",
    MT5_SERVER="Exness-MT5Trial",
    MT5_PATH="",
    MT5_ALLOW_REAL=False,
    MT5_MAGIC=260512,
    MT5_DEVIATION=20,
    CASH_RESERVE_RATIO="0.05",
)


class FakeMt5:
    TIMEFRAME_D1 = 16408
    TRADE_ACTION_DEAL = 1
    ORDER_TYPE_BUY = 0
    ORDER_TYPE_SELL = 1
    ORDER_FILLING_FOK = 0
    ORDER_FILLING_IOC = 1
    ORDER_FILLING_RETURN = 2
    ORDER_TIME_GTC = 0

    def __init__(self, login=111, trade_mode=0, algo=True, retcode=10009, equity=100000.0):
        self.account = SimpleNamespace(
            login=login, trade_mode=trade_mode, trade_allowed=True, currency="USD",
            equity=equity, server="Exness-MT5Trial", company="Exness", leverage=100,
        )
        self.terminal = SimpleNamespace(trade_allowed=algo)
        self.symbols = {
            "XAUUSDm": SimpleNamespace(
                name="XAUUSDm", trade_contract_size=100.0, volume_min=0.01, volume_step=0.01,
                volume_max=200.0, currency_profit="USD", currency_base="XAU",
                filling_mode=1, description="Gold vs US Dollar",
            ),
            "GBPUSDm": SimpleNamespace(
                name="GBPUSDm", trade_contract_size=100000.0, volume_min=0.01, volume_step=0.01,
                volume_max=200.0, currency_profit="USD", currency_base="GBP",
                filling_mode=2, description="Great Britain Pound vs US Dollar",
            ),
            "USDJPYm": SimpleNamespace(
                name="USDJPYm", trade_contract_size=100000.0, volume_min=0.01, volume_step=0.01,
                volume_max=200.0, currency_profit="JPY", currency_base="USD",
                filling_mode=1, description="US Dollar vs Japanese Yen",
            ),
            "GBPJPYm": SimpleNamespace(
                name="GBPJPYm", trade_contract_size=100000.0, volume_min=0.01, volume_step=0.01,
                volume_max=200.0, currency_profit="JPY", currency_base="GBP",
                filling_mode=1, description="Great Britain Pound vs Japanese Yen",
            ),
        }
        self.ticks = {
            "XAUUSDm": SimpleNamespace(bid=1999.5, ask=2000.5),
            "GBPUSDm": SimpleNamespace(bid=1.2699, ask=1.2701),
            "USDJPYm": SimpleNamespace(bid=149.99, ask=150.01),
            "GBPJPYm": SimpleNamespace(bid=189.99, ask=190.01),
        }
        self.positions = []
        self.requests = []
        self.history = {}
        self.retcode = retcode
        self.next_ticket = 1000
        self.init_kwargs = None

    # Session
    def initialize(self, **kwargs):
        self.init_kwargs = kwargs
        return True

    def shutdown(self):
        pass

    def last_error(self):
        return (1, "Success")

    def account_info(self):
        return self.account

    def terminal_info(self):
        return self.terminal

    # Symboles
    def symbol_select(self, name, enable):
        return name in self.symbols

    def symbol_info(self, name):
        return self.symbols.get(name)

    def symbols_get(self, group):
        prefix = group.rstrip("*")
        return tuple(info for name, info in self.symbols.items() if name.startswith(prefix))

    def symbol_info_tick(self, name):
        return self.ticks.get(name)

    def copy_rates_range(self, symbol, timeframe, start, end):
        return [
            {
                "time": int(datetime.combine(day, time(0), tzinfo=dt_timezone.utc).timestamp()),
                "open": close, "high": close, "low": close, "close": close, "tick_volume": 10,
            }
            for day, close in self.history.get(symbol, [])
            if start.date() <= day <= end.date()
        ]

    # Positions et ordres
    def add_position(self, symbol, side, volume, price_open, profit=0.0):
        self.next_ticket += 1
        self.positions.append(
            SimpleNamespace(
                ticket=self.next_ticket, symbol=symbol, type=0 if side == "BUY" else 1,
                volume=volume, price_open=price_open,
                price_current=self.ticks[symbol].bid, profit=profit, swap=0.0,
            )
        )

    def positions_get(self, symbol=None):
        return tuple(p for p in self.positions if symbol in (None, p.symbol))

    def order_send(self, request):
        self.requests.append(request)
        if self.retcode != 10009:
            return SimpleNamespace(retcode=self.retcode, comment="Rejected", order=0, volume=0.0, price=0.0)
        if "position" in request:
            position = next(p for p in self.positions if p.ticket == request["position"])
            position.volume = round(position.volume - request["volume"], 2)
            if position.volume <= 0:
                self.positions.remove(position)
        else:
            side = "BUY" if request["type"] == self.ORDER_TYPE_BUY else "SELL"
            self.add_position(request["symbol"], side, request["volume"], request["price"])
            self.positions[-1].price_current = request["price"]
        self.next_ticket += 1
        return SimpleNamespace(
            retcode=10009, comment="Done", order=self.next_ticket,
            volume=request["volume"], price=request["price"],
        )


def make_instruments():
    gold = Stock.objects.create(
        ticker="XAUUSD", name="Or / USD", asset_class="METAL",
        broker_symbol="XAUUSDm", unit_label="onces",
    )
    pound = Stock.objects.create(
        ticker="GBPUSD", name="Livre / USD", asset_class="FOREX",
        broker_symbol="GBPUSDm", unit_label="GBP",
    )
    return gold, pound


def make_portfolio(*instruments, allow_short=False, equity="100000.00"):
    portfolio = Portfolio.objects.create(
        name="Exness démo", initial_cash=Decimal(equity), current_cash=Decimal(equity),
        total_value=Decimal(equity), broker=Portfolio.MT5, strategy=Portfolio.TIME_SERIES,
        allow_short=allow_short, mt5_login="111",
    )
    portfolio.instruments.set(instruments)
    return portfolio


def make_signal(portfolio, stock, target):
    return TradingSignal.objects.create(
        stock=stock, portfolio=portfolio, signal_date=date(2026, 12, 3),
        signal_type="BUY" if Decimal(target) > 0 else "SELL", target_value=Decimal(target),
    )


@override_settings(**MT5_SETTINGS)
class Mt5SizingTests(TestCase):
    def setUp(self):
        self.fake = FakeMt5()
        self.executor = Mt5Executor(self.fake)
        self.executor.connect()

    def test_exposure_is_converted_to_lots_rounded_down_to_the_step(self):
        gold = self.fake.symbols["XAUUSDm"]
        # 47 500 $ / (100 onces × 2 000 $) = 0,2375 lot -> 0,23
        self.assertEqual(self.executor.lots_for_exposure(gold, Decimal("47500"), Decimal("2000")), Decimal("0.23"))
        self.assertEqual(self.executor.lots_for_exposure(gold, Decimal("-47500"), Decimal("2000")), Decimal("-0.23"))
        # Sous le lot minimum : pas de position plutôt qu'un ordre refusé
        self.assertEqual(self.executor.lots_for_exposure(gold, Decimal("1000"), Decimal("2000")), Decimal("0"))

    def test_yen_pairs_are_converted_to_dollars(self):
        usdjpy, gbpjpy = self.fake.symbols["USDJPYm"], self.fake.symbols["GBPJPYm"]
        self.assertEqual(self.executor.conversion_rate(self.fake.symbols["GBPUSDm"]), Decimal("1"))
        self.assertEqual(self.executor.conversion_rate(gbpjpy), Decimal("1") / Decimal("150"))
        # 1 lot USDJPY = 100 000 $ : 5 000 $ -> 0,05 lot
        rate = self.executor.conversion_rate(usdjpy)
        self.assertEqual(self.executor.lots_for_exposure(usdjpy, Decimal("5000"), Decimal("150"), rate), Decimal("0.05"))
        # 1 lot GBPJPY = 100 000 £ × 190 / 150 ≈ 126 667 $ : 5 000 $ -> 0,039 -> 0,03 lot
        self.assertEqual(self.executor.lots_for_exposure(gbpjpy, Decimal("5000"), Decimal("190"), rate), Decimal("0.03"))

    def test_quote_currency_without_conversion_pair_is_refused(self):
        self.fake.symbols["EURCHFm"] = SimpleNamespace(
            name="EURCHFm", currency_profit="CHF", currency_base="EUR",
        )
        with self.assertRaisesMessage(ValueError, "USDCHF"):
            self.executor.conversion_rate(self.fake.symbols["EURCHFm"])

    def test_filling_mode_follows_the_symbol(self):
        self.assertEqual(Mt5Executor._filling_mode(self.fake, self.fake.symbols["XAUUSDm"]), self.fake.ORDER_FILLING_FOK)
        self.assertEqual(Mt5Executor._filling_mode(self.fake, self.fake.symbols["GBPUSDm"]), self.fake.ORDER_FILLING_IOC)

    def test_credentials_from_settings_are_passed_to_the_terminal(self):
        self.assertEqual(self.fake.init_kwargs, {"login": 111, "password": "secret", "server": "Exness-MT5Trial"})


@override_settings(**MT5_SETTINGS)
class Mt5OrderTests(TestCase):
    def setUp(self):
        self.gold, self.pound = make_instruments()
        self.portfolio = make_portfolio(self.gold, self.pound, allow_short=True)
        self.fake = FakeMt5()
        self.executor = Mt5Executor(self.fake)

    def test_flat_to_long_opens_one_buy_order(self):
        signal = make_signal(self.portfolio, self.gold, "47500")

        trades = self.executor.execute_signal(signal)

        self.assertEqual(len(trades), 1)
        request = self.fake.requests[0]
        self.assertEqual((request["symbol"], request["type"], request["volume"]), ("XAUUSDm", 0, 0.23))
        self.assertEqual(request["magic"], 260512)
        self.assertNotIn("position", request)
        trade = trades[0]
        self.assertEqual((trade.trade_type, trade.status), ("BUY", "FILLED"))
        self.assertEqual(trade.quantity, Decimal("23"))  # 0,23 lot = 23 onces
        signal.refresh_from_db()
        self.assertTrue(signal.is_executed)

    def test_yen_pair_order_is_sized_and_valued_in_dollars(self):
        yen = Stock.objects.create(
            ticker="GBPJPY", asset_class="FOREX", broker_symbol="GBPJPYm", unit_label="GBP",
        )
        self.assertEqual(yen.quote_currency, "JPY")
        signal = make_signal(self.portfolio, yen, "12700")

        trade = self.executor.execute_signal(signal)[0]

        self.assertEqual(self.fake.requests[0]["volume"], 0.10)  # 12 700 / 126 667 $
        self.assertEqual(trade.quantity, Decimal("10000"))  # 10 000 GBP
        self.assertAlmostEqual(float(trade.order_value), 10000 * 190.01 / 150, places=1)

    def test_long_to_short_closes_the_buy_then_opens_a_sell(self):
        self.fake.add_position("XAUUSDm", "BUY", 0.30, 1900.0)
        signal = make_signal(self.portfolio, self.gold, "-47500")

        self.executor.execute_signal(signal)

        close, open_ = self.fake.requests
        self.assertEqual((close["type"], close["volume"]), (1, 0.30))
        self.assertIn("position", close)
        self.assertEqual((open_["type"], open_["volume"]), (1, 0.23))
        self.assertNotIn("position", open_)
        self.assertEqual([(p.type, p.volume) for p in self.fake.positions], [(1, 0.23)])

    def test_signal_already_at_target_sends_nothing(self):
        self.fake.add_position("XAUUSDm", "BUY", 0.23, 1950.0)
        signal = make_signal(self.portfolio, self.gold, "47500")

        self.assertEqual(self.executor.execute_signal(signal), [])
        self.assertEqual(self.fake.requests, [])
        signal.refresh_from_db()
        self.assertTrue(signal.is_executed)

    def test_target_zero_closes_the_position(self):
        self.fake.add_position("GBPUSDm", "SELL", 0.40, 1.30)
        signal = make_signal(self.portfolio, self.pound, "0")

        self.executor.execute_signal(signal)

        self.assertEqual(len(self.fake.requests), 1)
        self.assertEqual(self.fake.requests[0]["type"], 0)
        self.assertEqual(self.fake.positions, [])

    def test_rejected_order_is_recorded_and_signal_stays_open(self):
        self.fake.retcode = 10018
        signal = make_signal(self.portfolio, self.gold, "47500")

        with self.assertRaisesMessage(RuntimeError, "marché fermé"):
            self.executor.execute_signal(signal)

        trade = Trade.objects.get()
        self.assertEqual(trade.status, "REJECTED")
        self.assertIn("10018", trade.error_message)
        signal.refresh_from_db()
        self.assertFalse(signal.is_executed)

    def test_real_account_is_refused_by_default(self):
        self.fake.account.trade_mode = 2
        signal = make_signal(self.portfolio, self.gold, "47500")

        with self.assertRaisesMessage(RuntimeError, "MT5_ALLOW_REAL"):
            self.executor.execute_signal(signal)
        self.assertEqual(self.fake.requests, [])

    @override_settings(MT5_ALLOW_REAL=True)
    def test_real_account_allowed_when_explicitly_enabled(self):
        self.fake.account.trade_mode = 2
        self.executor.execute_signal(make_signal(self.portfolio, self.gold, "47500"))
        self.assertEqual(len(self.fake.requests), 1)

    def test_wrong_account_is_refused(self):
        self.fake.account.login = 999

        with self.assertRaisesMessage(RuntimeError, "compte 999"):
            self.executor.execute_signal(make_signal(self.portfolio, self.gold, "47500"))
        self.assertEqual(self.fake.requests, [])

    def test_algo_trading_disabled_is_explained(self):
        self.fake.terminal.trade_allowed = False

        with self.assertRaisesMessage(RuntimeError, "Algo Trading"):
            self.executor.execute_signal(make_signal(self.portfolio, self.gold, "47500"))


@override_settings(**MT5_SETTINGS)
class Mt5SyncTests(TestCase):
    def test_positions_and_equity_are_copied_from_the_account(self):
        gold, pound = make_instruments()
        portfolio = make_portfolio(gold, pound, allow_short=True)
        stale = Position.objects.create(portfolio=portfolio, stock=pound, quantity=Decimal("5000"))
        fake = FakeMt5(equity=101250.0)
        fake.add_position("XAUUSDm", "BUY", 0.20, 1900.0, profit=1990.0)

        positions = Mt5Executor(fake).sync_portfolio_positions(portfolio)

        self.assertEqual(len(positions), 1)
        position = positions[0]
        self.assertEqual(position.quantity, Decimal("20"))
        self.assertEqual(position.current_value, Decimal("39990.0000"))  # 20 onces × 1 999,50
        self.assertEqual(position.unrealized_pnl, Decimal("1990.00"))
        stale.refresh_from_db()
        self.assertEqual(stale.quantity, 0)
        portfolio.refresh_from_db()
        self.assertEqual(portfolio.total_value, Decimal("101250.00"))
        self.assertEqual(portfolio.current_cash, Decimal("61260.00"))

    def test_short_position_has_a_negative_quantity(self):
        gold, pound = make_instruments()
        portfolio = make_portfolio(gold, pound, allow_short=True)
        fake = FakeMt5()
        fake.add_position("GBPUSDm", "SELL", 0.30, 1.30, profit=903.0)

        position = Mt5Executor(fake).sync_portfolio_positions(portfolio)[0]

        self.assertEqual(position.quantity, Decimal("-30000"))
        self.assertGreater(position.unrealized_pnl_percent, 0)

    def test_daily_prices_are_imported_once(self):
        gold, _ = make_instruments()
        fake = FakeMt5()
        fake.history["XAUUSDm"] = [(date(2026, 11, 30), 2010.5), (date(2026, 12, 1), 2020.25)]
        executor = Mt5Executor(fake)
        executor.connect()

        self.assertEqual(executor.import_daily_prices(gold, until=date(2026, 12, 3)), 2)
        self.assertEqual(executor.import_daily_prices(gold, until=date(2026, 12, 3)), 0)
        self.assertEqual(
            list(PriceData.objects.order_by("date").values_list("close", flat=True)),
            [Decimal("2010.5000"), Decimal("2020.2500")],
        )


@override_settings(**MT5_SETTINGS)
class TimeSeriesSignalTests(TestCase):
    def setUp(self):
        self.gold, self.pound = make_instruments()
        self.day = date(2026, 12, 3)

    def _scores(self, gold_trend, pound_trend):
        scores = {}
        for stock, trend in ((self.gold, gold_trend), (self.pound, pound_trend)):
            scores[stock.pk] = MomentumScore.objects.create(
                stock=stock, calculation_date=self.day, momentum_score=Decimal(trend),
                period_start=self.day - timedelta(days=365), period_end=self.day - timedelta(days=30),
            )
        return scores

    def test_positive_trend_buys_negative_trend_stays_in_cash(self):
        portfolio = make_portfolio(self.gold, self.pound)
        signals = MomentumTradingStrategy.generate_time_series_signals(
            portfolio, self._scores("0.18", "-0.04"), self.day
        )
        by_ticker = {signal.stock.ticker: signal for signal in signals}
        # 100 000 $ × 95 % / 2 instruments = 47 500 $ chacun
        self.assertEqual((by_ticker["XAUUSD"].signal_type, by_ticker["XAUUSD"].target_value), ("BUY", Decimal("47500.00")))
        self.assertEqual((by_ticker["GBPUSD"].signal_type, by_ticker["GBPUSD"].target_value), ("HOLD", Decimal("0")))

    def test_negative_trend_closes_a_held_position(self):
        portfolio = make_portfolio(self.gold, self.pound)
        Position.objects.create(portfolio=portfolio, stock=self.pound, quantity=Decimal("30000"))
        signals = MomentumTradingStrategy.generate_time_series_signals(
            portfolio, self._scores("0.18", "-0.04"), self.day
        )
        pound_signal = next(signal for signal in signals if signal.stock == self.pound)
        self.assertEqual((pound_signal.signal_type, pound_signal.target_value), ("SELL", Decimal("0")))

    def test_negative_trend_goes_short_when_allowed(self):
        portfolio = make_portfolio(self.gold, self.pound, allow_short=True)
        signals = MomentumTradingStrategy.generate_time_series_signals(
            portfolio, self._scores("0.18", "-0.04"), self.day
        )
        pound_signal = next(signal for signal in signals if signal.stock == self.pound)
        self.assertEqual((pound_signal.signal_type, pound_signal.target_value), ("SELL", Decimal("-47500.00")))

    def test_metals_and_currencies_stay_out_of_the_equity_quintiles(self):
        equity = Stock.objects.create(ticker="AAPL", name="Apple")
        for stock, trend in ((equity, "0.10"), (self.gold, "0.50")):
            MomentumScore.objects.create(
                stock=stock, calculation_date=self.day, momentum_score=Decimal(trend),
                period_start=self.day - timedelta(days=365), period_end=self.day - timedelta(days=30),
            )
        MomentumScore.calculate_quintiles_for_date(self.day)
        self.assertEqual(MomentumScore.objects.get(stock=equity).rank, 1)
        self.assertIsNone(MomentumScore.objects.get(stock=self.gold).rank)


@override_settings(**MT5_SETTINGS)
class TimeSeriesRebalanceTests(TestCase):
    def test_full_rebalance_imports_prices_scores_and_trades(self):
        gold, pound = make_instruments()
        portfolio = make_portfolio(gold, pound)
        day = date(2026, 12, 3)
        fake = FakeMt5()
        start = day - timedelta(days=420)
        fake.history["XAUUSDm"] = [(start + timedelta(days=i), 1500 + i) for i in range(421)]
        fake.history["GBPUSDm"] = [(start + timedelta(days=i), round(1.40 - i * 0.0003, 4)) for i in range(421)]

        with patch("trading.services.mt5_client.get_mt5_executor", return_value=Mt5Executor(fake)):
            strategy = MomentumTradingStrategy(portfolio)
            self.assertTrue(strategy.validate_strategy_setup()["is_valid"])
            event = strategy.execute_rebalance(day)

        self.assertEqual(event.execution_status, "COMPLETED")
        self.assertEqual(event.portfolio, portfolio)
        self.assertEqual((event.total_stocks_analyzed, event.buy_signals_generated), (2, 1))
        self.assertEqual([(r["symbol"], r["type"], r["volume"]) for r in fake.requests], [("XAUUSDm", 0, 0.23)])
        portfolio.refresh_from_db()
        self.assertEqual(portfolio.positions.exclude(quantity=0).get().stock, gold)
        self.assertEqual(portfolio.total_value, Decimal("100000.00"))

        # Relancer le même jour ne repasse aucun ordre.
        with patch("trading.services.mt5_client.get_mt5_executor", return_value=Mt5Executor(fake)):
            MomentumTradingStrategy(portfolio).execute_rebalance(day)
        self.assertEqual(len(fake.requests), 1)


class PortfolioFormTests(TestCase):
    def setUp(self):
        self.gold, _ = make_instruments()

    def _form(self, **overrides):
        data = {
            "name": "Exness", "initial_cash": "10000", "broker": Portfolio.MT5,
            "strategy": Portfolio.TIME_SERIES, "instruments": [self.gold.pk], "mt5_login": "12345678",
        }
        data.update(overrides)
        return PortfolioForm(data)

    def test_valid_mt5_portfolio(self):
        form = self._form()
        self.assertTrue(form.is_valid(), form.errors)
        portfolio = form.save()
        self.assertEqual(list(portfolio.instruments.all()), [self.gold])
        self.assertTrue(portfolio.is_connected)

    def test_mt5_requires_time_series_instruments_and_login(self):
        form = self._form(strategy=Portfolio.CROSS_SECTIONAL, instruments=[], mt5_login="abc")
        self.assertFalse(form.is_valid())
        self.assertEqual(set(form.errors), {"strategy", "instruments", "mt5_login"})

    def test_time_series_is_refused_with_snaptrade(self):
        form = self._form(broker=Portfolio.SNAPTRADE)
        self.assertFalse(form.is_valid())
        self.assertIn("strategy", form.errors)


class Mt5PortfolioPageTests(TestCase):
    def test_detail_page_shows_the_mt5_account_and_short_positions(self):
        gold, pound = make_instruments()
        portfolio = make_portfolio(gold, pound, allow_short=True)
        Position.objects.create(
            portfolio=portfolio, stock=pound, quantity=Decimal("-30000"),
            current_price=Decimal("1.27"), current_value=Decimal("-38100"),
        )

        html = self.client.get(f"/portfolios/{portfolio.pk}/").content.decode()

        self.assertIn("compte MT5 n° 111", html)
        self.assertIn("Vendeur", html)
        self.assertIn("GBP</span>", html)
        self.assertNotIn("Connecter Alpaca paper", html)
        self.assertNotIn("flex: -", html)


@override_settings(**MT5_SETTINGS)
class Mt5SmallAccountTests(TestCase):
    def test_exposure_below_the_minimum_lot_is_reported_not_silently_skipped(self):
        gold, pound = make_instruments()
        portfolio = make_portfolio(gold, pound, equity="500.00")
        fake = FakeMt5(equity=500.0)
        signal = make_signal(portfolio, pound, "237.50")

        with self.assertRaisesMessage(ValueError, "plus petit ordre possible"):
            Mt5Executor(fake).execute_signal(signal)

        self.assertEqual(fake.requests, [])
        signal.refresh_from_db()
        self.assertFalse(signal.is_executed)

    def test_hold_signal_is_shown_as_no_order(self):
        gold, pound = make_instruments()
        portfolio = make_portfolio(gold, pound)
        TradingSignal.objects.create(
            stock=gold, portfolio=portfolio, signal_date=date(2026, 12, 4),
            signal_type="HOLD", target_value=Decimal("0"),
        )
        html = self.client.get("/signals/").content.decode()
        self.assertIn("Aucun ordre, reste en liquidités", html)
        self.assertNotIn("À transmettre", html)


@override_settings(**MT5_SETTINGS)
class PositionSizeTests(TestCase):
    def setUp(self):
        self.gold, self.pound = make_instruments()

    def test_each_position_is_a_fixed_share_of_the_capital(self):
        portfolio = make_portfolio(self.gold, self.pound)
        portfolio.position_size_percent = Decimal("2.5")
        self.assertEqual(portfolio.position_budget(2), Decimal("2500.00"))  # 2,5 % de 100 000 $

    def test_without_setting_the_reserve_is_split_equally(self):
        portfolio = make_portfolio(self.gold, self.pound)
        self.assertEqual(portfolio.position_budget(2), Decimal("47500.00"))

    def test_total_never_exceeds_the_investable_equity(self):
        portfolio = make_portfolio(self.gold, self.pound)
        portfolio.position_size_percent = Decimal("60")
        self.assertEqual(portfolio.position_budget(2), Decimal("47500.00"))

    def test_signals_use_the_position_size(self):
        portfolio = make_portfolio(self.gold, self.pound)
        portfolio.position_size_percent = Decimal("2.5")
        portfolio.save()
        day = date(2026, 12, 4)
        scores = {
            stock.pk: MomentumScore.objects.create(
                stock=stock, calculation_date=day, momentum_score=Decimal("0.05"),
                period_start=day - timedelta(days=365), period_end=day - timedelta(days=30),
            )
            for stock in (self.gold, self.pound)
        }
        signals = MomentumTradingStrategy.generate_time_series_signals(portfolio, scores, day)
        self.assertEqual({signal.target_value for signal in signals}, {Decimal("2500.00")})
