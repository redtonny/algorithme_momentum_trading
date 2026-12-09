from datetime import date, timedelta
from decimal import Decimal

import numpy as np
import pandas as pd
from django.test import TestCase

from portfolio.models import Portfolio
from trading.models import BacktestRun, PriceData, Stock
from trading.services.backtest import BacktestConfig, performance, run_backtest
from trading.services.backtest_runner import perform_backtest


def daily_prices(start="2020-01-01", days=900, **paths):
    """Clôtures journalières (jours ouvrés) : ticker -> rendement quotidien constant."""
    index = pd.bdate_range(start, periods=days)
    return pd.DataFrame(
        {ticker: 100 * (1 + daily) ** np.arange(days) for ticker, daily in paths.items()},
        index=index,
    )


class TimeSeriesBacktestTests(TestCase):
    def test_long_only_profits_from_an_uptrend_and_stays_out_of_a_downtrend(self):
        prices = daily_prices(UP=0.001, DOWN=-0.001)
        result = run_backtest(prices, BacktestConfig("TIME_SERIES", initial_capital=100_000))

        self.assertGreater(result.metrics["total_return"], 0)
        self.assertGreater(result.rebalances, 20)
        # Seule la moitié « hausse » est investie : exposition proche de 47,5 %.
        self.assertAlmostEqual(result.exposure.iloc[-1], 0.475, delta=0.08)

    def test_short_selling_profits_from_the_downtrend(self):
        prices = daily_prices(DOWN=-0.001)
        flat = run_backtest(prices, BacktestConfig("TIME_SERIES"))
        short = run_backtest(prices, BacktestConfig("TIME_SERIES", allow_short=True))

        self.assertAlmostEqual(flat.metrics["total_return"], 0, places=6)
        self.assertGreater(short.metrics["total_return"], 0)

    def test_position_size_and_minimum_step_are_applied(self):
        prices = daily_prices(UP=0.0005)
        result = run_backtest(
            prices,
            BacktestConfig(
                "TIME_SERIES", initial_capital=200_000, position_size_percent=2.5,
                unit_step={"UP": 1.0}, cost_bps=0,
            ),
        )
        # 2,5 % de 200 000 $ = 5 000 $, arrondi à l'unité entière inférieure.
        self.assertLessEqual(result.exposure.max(), 0.026)
        self.assertGreater(result.exposure.max(), 0.02)

    def test_history_shorter_than_a_year_is_refused(self):
        with self.assertRaisesMessage(ValueError, "12 mois"):
            run_backtest(daily_prices(days=200, UP=0.001), BacktestConfig("TIME_SERIES"))


class CurrencyConversionBacktestTests(TestCase):
    def test_rates_of_one_change_nothing(self):
        prices = daily_prices(UP=0.001, DOWN=-0.0005)
        plain = run_backtest(prices, BacktestConfig("TIME_SERIES"))
        ones = run_backtest(prices, BacktestConfig("TIME_SERIES"), fx=prices * 0 + 1)
        self.assertAlmostEqual(plain.equity.iloc[-1], ones.equity.iloc[-1], places=6)

    def test_yen_quoted_pair_is_sized_and_valued_in_dollars(self):
        # USDJPY qui monte de 150 à ~180 : 1 yen = 1 / USDJPY dollar.
        prices = daily_prices(USDJPY=0.0002) * 1.5
        fx = 1 / prices
        result = run_backtest(prices, BacktestConfig("TIME_SERIES", cost_bps=0), fx=fx)

        # Exposition = 95 % du capital en dollars (et non 95 % × 150).
        self.assertAlmostEqual(result.exposure.iloc[0], 0.95, delta=0.01)
        # Un long USDJPY gagne en dollars quand le yen baisse.
        self.assertGreater(result.metrics["total_return"], 0)
        self.assertLess(result.metrics["total_return"], 0.3)


class CrossSectionalBacktestTests(TestCase):
    def test_buys_the_top_quintile_and_beats_an_equal_weight_universe(self):
        paths = {f"S{i}": (i - 4) * 0.0004 for i in range(10)}  # S9 monte le plus, S0 baisse
        result = run_backtest(daily_prices(**paths), BacktestConfig("CROSS_SECTIONAL", cost_bps=0))

        self.assertGreater(result.trades, 0)
        self.assertGreater(result.metrics["cagr"], result.benchmark_metrics["cagr"])


class PerformanceTests(TestCase):
    def test_metrics_of_a_known_curve(self):
        index = pd.bdate_range("2024-01-01", periods=4)
        metrics = performance(pd.Series([100.0, 120.0, 90.0, 110.0], index=index))
        self.assertAlmostEqual(metrics["total_return"], 0.10)
        self.assertAlmostEqual(metrics["max_drawdown"], -0.25)


class BacktestRunnerTests(TestCase):
    def test_backtest_from_stored_prices_is_saved(self):
        gold = Stock.objects.create(ticker="XAUUSD", asset_class="METAL", broker_symbol="XAUUSDm")
        portfolio = Portfolio.objects.create(
            name="Exness", initial_cash=Decimal("200000"), current_cash=Decimal("200000"),
            total_value=Decimal("200000"), broker=Portfolio.MT5, strategy=Portfolio.TIME_SERIES,
            position_size_percent=Decimal("2.5"), mt5_login="111",
        )
        portfolio.instruments.set([gold])
        start = date.today() - timedelta(days=900)
        PriceData.objects.bulk_create(
            PriceData(
                stock=gold, date=start + timedelta(days=i), open_price=1, high=1, low=1,
                close=Decimal(str(round(1500 * 1.0004 ** i, 4))),
            )
            for i in range(900)
        )

        run = perform_backtest(portfolio, years=2, fetch=False)

        self.assertEqual(BacktestRun.objects.get(), run)
        self.assertGreater(run.metrics["total_return"], 0)
        self.assertEqual(run.parameters["position_size_percent"], 2.5)
        self.assertEqual(run.curve[0][2], 200000.0)
        self.assertTrue(any("Lots non arrondis" in note for note in run.notes))


class BacktestPageTests(TestCase):
    def setUp(self):
        self.portfolio = Portfolio.objects.create(
            name="Exness", initial_cash=Decimal("200000"), current_cash=Decimal("200000"),
            total_value=Decimal("200000"), broker=Portfolio.MT5, strategy=Portfolio.TIME_SERIES,
            mt5_login="111",
        )

    def test_page_without_backtest_explains_how_to_start(self):
        response = self.client.get(f"/portfolios/{self.portfolio.pk}/backtest/")
        self.assertContains(response, "Aucun backtest pour ce portefeuille")

    def test_page_shows_metrics_charts_and_table(self):
        BacktestRun.objects.create(
            portfolio=self.portfolio, start_date=date(2025, 1, 2), end_date=date(2025, 3, 3),
            metrics={"cagr": 0.0123, "volatility": 0.05, "sharpe": 0.42, "max_drawdown": -0.08, "positive_months": 0.5},
            benchmark_metrics={"cagr": 0.06, "volatility": 0.1, "sharpe": 0.54, "max_drawdown": -0.21, "positive_months": 0.55},
            parameters={"initial_capital": 200000, "position_size_percent": 2.5, "reserve_ratio": 0.05, "cost_bps": 2, "instruments": ["GBPUSD", "XAUUSD"]},
            curve=[["2025-01-02", 200000, 200000, 0.02], ["2025-02-03", 201000, 190000, 0.02], ["2025-03-03", 202469, 210000, 0.02]],
        )
        html = self.client.get(f"/portfolios/{self.portfolio.pk}/backtest/").content.decode()

        self.assertIn("+1,2\u202f%", html)  # rendement annuel
        self.assertIn("0,42", html)  # Sharpe
        self.assertIn("bt-line-strategy", html)
        self.assertIn("févr. 2025", html)  # tableau mois par mois
        self.assertNotRegex(html, r'(?:cx|cy|y1|y2)="\d+,\d')  # coordonnées SVG non localisées
