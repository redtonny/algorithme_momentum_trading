from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import TestCase
from django.test import override_settings
from django.urls import reverse

from portfolio.models import Portfolio, Position, Trade
from trading.models import MomentumScore, Stock, TradingSignal
from trading.models import PriceData
from trading.services.momentum_universe import (
	GOLD_TICKER,
	SP500_LARGE_CAPS,
	sync_momentum_universe,
)


class TradingSignalGenerationTests(TestCase):
	def test_post_generates_and_submits_buy_and_sell_signals(self):
		portfolio = Portfolio.objects.create(
			name="Test portfolio",
			initial_cash=Decimal("1000.00"),
			current_cash=Decimal("1000.00"),
			total_value=Decimal("1000.00"),
		)
		stocks = [
			Stock.objects.create(ticker=f"T{i}", name=f"Stock {i}")
			for i in range(5)
		]
		for rank, stock in enumerate(stocks):
			MomentumScore.objects.create(
				stock=stock,
				calculation_date=date.today(),
				momentum_score=Decimal(rank),
				period_start=date.today() - timedelta(days=365),
				period_end=date.today() - timedelta(days=30),
			)
		Position.objects.create(
			portfolio=portfolio,
			stock=stocks[0],
			quantity=3,
			current_value=Decimal("30.00"),
		)

		with patch("trading.views.MomentumCalculator") as calculator_class:
			with patch("trading.views.get_trading_executor") as get_executor:
				executor = get_executor.return_value

				def submit_signal(signal):
					signal.is_executed = True
					signal.save(update_fields=["is_executed"])

				executor.execute_signal.side_effect = submit_signal
				calculator_class.return_value.calculate_momentum_scores_bulk.return_value = list(
					MomentumScore.objects.filter(calculation_date=date.today())
				)
				response = self.client.post(
					reverse("trading:trading_signals"),
					{
						"portfolio": portfolio.pk,
						"tickers": ", ".join(stock.ticker for stock in stocks),
					},
				)
		self.assertEqual(Stock.objects.filter(is_active=True).count(), 5)
		calculator_class.assert_called_once()
		self.assertEqual(executor.execute_signal.call_count, 2)

		self.assertRedirects(
			response,
			f"{reverse('trading:trading_signals')}?portfolio={portfolio.pk}",
		)
		self.assertEqual(
			list(
				TradingSignal.objects.order_by("signal_type").values_list(
					"signal_type", "portfolio_id", "is_executed"
				)
			),
			[("BUY", portfolio.pk, True), ("SELL", portfolio.pk, True)],
		)


class SnapTradeOrderSubmissionTests(TestCase):
	@override_settings(SNAPTRADE_CLIENT_ID="client", SNAPTRADE_CLIENT_SECRET="secret")
	def test_buy_signal_submits_market_order_and_persists_broker_order_id(self):
		from trading.services.snaptrade_client import TradingExecutor

		portfolio = Portfolio.objects.create(
			name="SnapTrade portfolio",
			initial_cash=Decimal("1000.00"),
			current_cash=Decimal("1000.00"),
			total_value=Decimal("1000.00"),
			snaptrade_user_id="snap-user",
			snaptrade_account_id="snap-account",
			snaptrade_user_secret="user-secret",
		)
		stock = Stock.objects.create(ticker="AAPL", name="Apple")
		score = MomentumScore.objects.create(
			stock=stock,
			calculation_date=date.today(),
			momentum_score=Decimal("0.5"),
			period_start=date.today() - timedelta(days=365),
			period_end=date.today() - timedelta(days=30),
		)
		signal = TradingSignal.objects.create(
			stock=stock,
			portfolio=portfolio,
			signal_date=date.today(),
			signal_type="BUY",
			momemtum_score=score,
			target_value=Decimal("250.00"),
		)
		executor = TradingExecutor()
		response = SimpleNamespace(
			body=SimpleNamespace(
				brokerage_order_id="broker-order-123",
				status="PENDING",
			)
		)
		executor.snaptrade = Mock()
		executor.snaptrade.trading.place_force_order.return_value = response

		trade = executor.execute_signal(signal)

		executor.snaptrade.trading.place_force_order.assert_called_once_with(
			user_id="snap-user",
			user_secret="user-secret",
			account_id="snap-account",
			action="BUY",
			order_type="Market",
			time_in_force="Day",
			notional_value=250.0,
			symbol="AAPL",
			client_order_id=TradingExecutor.make_client_order_id(f"momentum-signal-{signal.pk}-1"),
		)
		trade.refresh_from_db()
		signal.refresh_from_db()
		self.assertEqual(trade.external_order_id, "broker-order-123")
		self.assertEqual(trade.status, "SUBMITTED")
		self.assertTrue(signal.is_executed)

	@override_settings(SNAPTRADE_CLIENT_ID="client", SNAPTRADE_CLIENT_SECRET="secret")
	def test_sell_signal_submits_sell_order_for_position_quantity(self):
		from trading.services.snaptrade_client import TradingExecutor

		portfolio = Portfolio.objects.create(
			name="SnapTrade portfolio",
			initial_cash=Decimal("1000.00"),
			current_cash=Decimal("1000.00"),
			total_value=Decimal("1000.00"),
			snaptrade_user_id="snap-user",
			snaptrade_account_id="snap-account",
			snaptrade_user_secret="user-secret",
		)
		stock = Stock.objects.create(ticker="AAPL", name="Apple")
		Position.objects.create(
			portfolio=portfolio,
			stock=stock,
			quantity=4,
			current_price=Decimal("50.00"),
			current_value=Decimal("200.00"),
		)
		score = MomentumScore.objects.create(
			stock=stock,
			calculation_date=date.today(),
			momentum_score=Decimal("-0.5"),
			period_start=date.today() - timedelta(days=365),
			period_end=date.today() - timedelta(days=30),
		)
		signal = TradingSignal.objects.create(
			stock=stock,
			portfolio=portfolio,
			signal_date=date.today(),
			signal_type="SELL",
			momemtum_score=score,
			target_quantity=4,
			target_value=Decimal("200.00"),
		)
		executor = TradingExecutor()
		executor.snaptrade = Mock()
		executor.snaptrade.trading.place_force_order.return_value = SimpleNamespace(
			body=SimpleNamespace(
				brokerage_order_id="broker-order-456",
				status="PENDING",
			)
		)

		trade = executor.execute_signal(signal)

		executor.snaptrade.trading.place_force_order.assert_called_once_with(
			user_id="snap-user",
			user_secret="user-secret",
			account_id="snap-account",
			action="SELL",
			order_type="Market",
			time_in_force="Day",
			units=4.0,
			symbol="AAPL",
			client_order_id=TradingExecutor.make_client_order_id(f"momentum-signal-{signal.pk}-1"),
		)
		self.assertEqual(trade.trade_type, "SELL")
		self.assertEqual(trade.quantity, 4)
		self.assertTrue(signal.is_executed)

	@override_settings(SNAPTRADE_CLIENT_ID="client", SNAPTRADE_CLIENT_SECRET="secret")
	def test_repeated_signal_does_not_submit_a_duplicate_order(self):
		from trading.services.snaptrade_client import TradingExecutor

		portfolio = Portfolio.objects.create(
			name="SnapTrade portfolio",
			initial_cash=Decimal("1000.00"),
			current_cash=Decimal("1000.00"),
			total_value=Decimal("1000.00"),
			snaptrade_user_id="snap-user",
			snaptrade_account_id="snap-account",
			snaptrade_user_secret="user-secret",
		)
		stock = Stock.objects.create(ticker="AAPL", name="Apple")
		score = MomentumScore.objects.create(
			stock=stock,
			calculation_date=date.today(),
			momentum_score=Decimal("0.5"),
			period_start=date.today() - timedelta(days=365),
			period_end=date.today() - timedelta(days=30),
		)
		signal = TradingSignal.objects.create(
			stock=stock,
			portfolio=portfolio,
			signal_date=date.today(),
			signal_type="BUY",
			momemtum_score=score,
			target_value=Decimal("250.00"),
		)
		executor = TradingExecutor()
		executor.snaptrade = Mock()
		Trade.objects.create(
			portfolio=portfolio,
			stock=stock,
			trade_type="BUY",
			quantity=0,
			status="PENDING",
			client_order_id=TradingExecutor.make_client_order_id(f"momentum-signal-{signal.pk}-1"),
		)

		with self.assertRaisesRegex(ValueError, "already attempted"):
			executor.execute_signal(signal)
		executor.snaptrade.trading.place_force_order.assert_not_called()


class MomentumUniverseTests(TestCase):
	@patch("trading.services.momentum_calculator.get_massive_client")
	def test_momentum_calculator_initializes_massive_client(self, get_client):
		from trading.services.momentum_calculator import MomentumCalculator

		client = object()
		get_client.return_value = client

		calculator = MomentumCalculator()

		self.assertIs(calculator.massive_client, client)

	@patch("trading.services.momentum_calculator.get_massive_client")
	def test_bulk_calculation_uses_initialized_massive_client(self, get_client):
		from trading.services.momentum_calculator import MomentumCalculator

		stock = Stock.objects.create(ticker="MSFT", name="Microsoft")
		get_client.return_value.fetch_bulk_momentum_data.return_value = {
			"MSFT": {"price_12m": 100, "price_1m": 110}
		}

		scores = MomentumCalculator().calculate_momentum_scores_bulk(
			stock_list=[stock], calculation_date=date.today()
		)

		self.assertEqual(len(scores), 1)
		self.assertEqual(scores[0].momentum_score, Decimal("0.1"))
		get_client.return_value.fetch_bulk_momentum_data.assert_called_once()

	@patch("trading.services.momentum_calculator.get_massive_client")
	def test_bulk_calculation_uses_stored_prices_before_calling_massive(self, get_client):
		from trading.services.momentum_calculator import MomentumCalculator

		stock = Stock.objects.create(ticker="AAPL", name="Apple")
		calculation_date = date(2026, 10, 26)
		for price_date, close in (
			(date(2025, 10, 23), Decimal("259.5800")),
			(date(2026, 9, 23), Decimal("337.0200")),
		):
			PriceData.objects.create(
				stock=stock,
				date=price_date,
				open_price=close,
				high=close,
				low=close,
				close=close,
				volume=0,
			)

		scores = MomentumCalculator().calculate_momentum_scores_bulk(
			stock_list=[stock], calculation_date=calculation_date
		)

		self.assertEqual(len(scores), 1)
		self.assertEqual(
			scores[0].momentum_score,
			(Decimal("337.0200") - Decimal("259.5800")) / Decimal("259.5800"),
		)
		get_client.return_value.fetch_bulk_momentum_data.assert_not_called()

	def test_sync_persists_51_scores_and_exposes_top_and_bottom_ten(self):
		class FakeMassiveClient:
			def __init__(self):
				self.client = self
				self.grouped_call = 0
				self.forex_call = 0

			def get_grouped_daily_aggs(self, date, **kwargs):
				self.grouped_call += 1
				close = 100 if self.grouped_call == 1 else 110
				return [
					SimpleNamespace(
						ticker=ticker,
						timestamp=int(
							datetime.combine(
								date, datetime.min.time(), tzinfo=timezone.utc
							).timestamp() * 1000
						),
						open=close,
						high=close,
						low=close,
						close=close,
						volume=1000,
					)
					for ticker in SP500_LARGE_CAPS
				]

			def list_aggs(self, ticker, multiplier, timespan, from_, to, **kwargs):
				self.forex_call += 1
				close = 100 if self.forex_call == 1 else 110
				return [
					SimpleNamespace(
						timestamp=int(
							datetime.combine(
								to, datetime.min.time(), tzinfo=timezone.utc
							).timestamp() * 1000
						),
						open=close,
						high=close,
						low=close,
						close=close,
						volume=0,
					)
				]

		calculation_date = date(2026, 10, 23)
		result = sync_momentum_universe(
			calculation_date=calculation_date,
			api_client=FakeMassiveClient(),
		)

		self.assertEqual(len(SP500_LARGE_CAPS), 50)
		self.assertEqual(result["scores_calculated"], 51)
		self.assertEqual(Stock.objects.filter(is_active=True).count(), 51)
		self.assertEqual(PriceData.objects.count(), 102)
		self.assertTrue(Stock.objects.filter(ticker=GOLD_TICKER).exists())
		self.assertEqual(
			MomentumScore.objects.filter(calculation_date=calculation_date).count(),
			51,
		)

		response = self.client.get(reverse("trading:momentum_scores"))

		self.assertEqual(response.status_code, 200)
		self.assertEqual(len(response.context["top_scores"]), 10)
		self.assertEqual(len(response.context["bottom_scores"]), 10)
		self.assertEqual(response.context["top_scores"][0].momentum_score, Decimal("0.1"))


class MomentumBackfillTests(TestCase):
	@patch("trading.services.momentum_calculator.get_massive_client")
	def test_backfill_persists_all_new_bars_and_skips_existing_dates(self, get_client):
		from trading.services.momentum_calculator import MomentumCalculator

		stock = Stock.objects.create(ticker="AAPL", name="Apple")
		client = Mock()
		client.fetch_stock_data.return_value = [
			{
				"date": date(2026, 10, day),
				"open": 100 + day,
				"high": 102 + day,
				"low": 99 + day,
				"close": 101 + day,
				"volume": 1000,
			}
			for day in (1, 2, 3)
		]
		get_client.return_value = client
		calculator = MomentumCalculator()

		created = calculator.backfill_price_data(stock, days_back=30)
		repeated = calculator.backfill_price_data(stock, days_back=30)

		self.assertEqual(created, 3)
		self.assertEqual(repeated, 0)
		self.assertEqual(stock.price_data.count(), 3)
		self.assertEqual(stock.price_data.order_by("date").first().ajusted_close, Decimal("102"))
		self.assertEqual(client.fetch_stock_data.call_count, 2)

	@patch("trading.services.momentum_calculator.get_massive_client")
	def test_validation_accepts_a_trading_year_of_price_data(self, get_client):
		from trading.services.momentum_calculator import MomentumCalculator

		stock = Stock.objects.create(ticker="MSFT", name="Microsoft")
		calculation_date = date(2026, 10, 26)
		price_rows = []
		for days_back in range(238):
			price_date = calculation_date - timedelta(days=days_back)
			close = Decimal("110") if days_back == 30 else Decimal("105")
			price_rows.append(
				PriceData(
					stock=stock,
					date=price_date,
					open_price=close,
					high=close,
					low=close,
					close=close,
					volume=1000,
				)
			)
		for days_back in (364, 365):
			price_rows.append(
				PriceData(
					stock=stock,
					date=calculation_date - timedelta(days=days_back),
					open_price=Decimal("100"),
					high=Decimal("100"),
					low=Decimal("100"),
					close=Decimal("100"),
					volume=1000,
				)
			)
		PriceData.objects.bulk_create(price_rows)
		get_client.return_value = Mock()

		result = MomentumCalculator().validate_momentum_calculation(
			stock, calculation_date
		)

		self.assertEqual(result["data_points_available"], 240)
		self.assertTrue(result["has_sufficient_data"])
		self.assertEqual(result["momentum_score"], Decimal("0.1"))

	@patch("trading.services.momentum_calculator.get_massive_client")
	def test_validate_momentum_uses_related_price_data_manager(self, get_client):
		from trading.services.momentum_calculator import MomentumCalculator

		stock = Stock.objects.create(ticker="AAPL", name="Apple")
		calculation_date = date(2026, 10, 26)
		for price_date, close in (
			(date(2025, 10, 23), Decimal("100")),
			(date(2026, 9, 23), Decimal("110")),
		):
			PriceData.objects.create(
				stock=stock,
				date=price_date,
				open_price=close,
				high=close,
				low=close,
				close=close,
				volume=0,
			)
		get_client.return_value = Mock()

		result = MomentumCalculator().validate_momentum_calculation(
			stock, calculation_date
		)

		self.assertEqual(result["data_points_available"], 2)
		self.assertEqual(result["momentum_score"], Decimal("0.1"))
		self.assertNotIn("error", result)

	def test_get_price_on_date_returns_none_for_empty_api_results(self):
		from trading.services.massive_client import MassiveApiClient

		client = MassiveApiClient.__new__(MassiveApiClient)
		client.fetch_stock_data = Mock(return_value=[])

		price = client.get_price_on_date("AAPL", date(2026, 10, 1))

		self.assertIsNone(price)



def make_connected_portfolio(**overrides):
	values = dict(
		name="Connected portfolio",
		initial_cash=Decimal("1000.00"),
		current_cash=Decimal("1000.00"),
		total_value=Decimal("1000.00"),
		snaptrade_user_id="snap-user",
		snaptrade_account_id="snap-account",
		snaptrade_user_secret="user-secret",
	)
	values.update(overrides)
	return Portfolio.objects.create(**values)


class PortfolioModelHelperTests(TestCase):
	def test_position_value_pnl_and_portfolio_total(self):
		portfolio = make_connected_portfolio(current_cash=Decimal("500.00"))
		stock = Stock.objects.create(ticker="AAPL", name="Apple")
		position = Position.objects.create(
			portfolio=portfolio,
			stock=stock,
			quantity=Decimal("2.5"),
			average_cost=Decimal("100"),
			current_price=Decimal("120"),
		)

		position.update_current_value()
		position.save()

		self.assertEqual(position.current_value, Decimal("300.0"))
		self.assertEqual(position.unrealized_pnl, Decimal("50.0"))
		self.assertEqual(position.unrealized_pnl_percent, Decimal("20"))
		self.assertEqual(portfolio.calculate_total_value(), Decimal("800.00"))
		self.assertTrue(portfolio.is_connected)

	def test_filled_buy_then_sell_updates_fractional_position(self):
		portfolio = make_connected_portfolio()
		stock = Stock.objects.create(ticker="NVDA", name="NVIDIA")
		buy = Trade.objects.create(
			portfolio=portfolio, stock=stock, trade_type="BUY", quantity=0,
			filled_quantity=Decimal("1.5"), filled_price=Decimal("200"), status="FILLED",
		)
		buy.update_position()
		position = Position.objects.get(portfolio=portfolio, stock=stock)
		self.assertEqual(position.quantity, Decimal("1.5"))
		self.assertEqual(position.average_cost, Decimal("200"))

		sell = Trade.objects.create(
			portfolio=portfolio, stock=stock, trade_type="SELL", quantity=Decimal("1.5"),
			filled_quantity=Decimal("1.5"), filled_price=Decimal("210"), status="FILLED",
		)
		sell.update_position()
		position.refresh_from_db()
		self.assertEqual(position.quantity, Decimal("0"))

	def test_quintiles_with_fewer_than_five_stocks(self):
		for index in range(3):
			MomentumScore.objects.create(
				stock=Stock.objects.create(ticker=f"Q{index}"),
				calculation_date=date(2026, 11, 2),
				momentum_score=Decimal(index),
				period_start=date(2025, 11, 2),
				period_end=date(2026, 10, 3),
			)

		MomentumScore.calculate_quintiles_for_date(date(2026, 11, 2))

		self.assertEqual(
			list(MomentumScore.objects.order_by("rank").values_list("stock__ticker", "quintile")),
			[("Q2", 1), ("Q1", 2), ("Q0", 4)],
		)


@override_settings(
	SNAPTRADE_CLIENT_ID="client", SNAPTRADE_CLIENT_SECRET="secret", SNAPTRADE_BROKER="ALPACA-PAPER"
)
class SnapTradeConnectionTests(TestCase):
	def make_executor(self):
		from trading.services.snaptrade_client import TradingExecutor

		executor = TradingExecutor()
		executor.snaptrade = Mock()
		return executor

	def test_connection_registers_user_and_returns_portal_url(self):
		portfolio = Portfolio.objects.create(
			name="New", initial_cash=Decimal("1"), current_cash=Decimal("1"), total_value=Decimal("1")
		)
		executor = self.make_executor()
		executor.snaptrade.authentication.register_snap_trade_user.return_value = SimpleNamespace(
			body={"userId": "user-1", "userSecret": "secret-1"}
		)
		executor.snaptrade.authentication.login_snap_trade_user.return_value = SimpleNamespace(
			body={"redirectURI": "https://app.snaptrade.com/portal"}
		)

		url = executor.get_connection_url(portfolio, "http://testserver/back")

		self.assertEqual(url, "https://app.snaptrade.com/portal")
		portfolio.refresh_from_db()
		self.assertEqual(portfolio.snaptrade_user_id, "user-1")
		self.assertEqual(portfolio.snaptrade_user_secret, "secret-1")
		executor.snaptrade.authentication.login_snap_trade_user.assert_called_once_with(
			user_id="user-1",
			user_secret="secret-1",
			custom_redirect="http://testserver/back",
			connection_type="trade",
			broker="ALPACA-PAPER",
		)

	def test_link_account_prefers_paper_account(self):
		portfolio = make_connected_portfolio(snaptrade_account_id="")
		executor = self.make_executor()
		executor.snaptrade.account_information.list_all_user_accounts.return_value = SimpleNamespace(
			body={"results": [{"id": "live-1", "is_paper": False}, {"id": "paper-1", "is_paper": True}]}
		)

		executor.link_account(portfolio)

		portfolio.refresh_from_db()
		self.assertEqual(portfolio.snaptrade_account_id, "paper-1")

	def test_sync_positions_and_cash_from_broker(self):
		portfolio = make_connected_portfolio()
		sold = Stock.objects.create(ticker="OLD")
		Position.objects.create(portfolio=portfolio, stock=sold, quantity=5, current_value=Decimal("50"))
		executor = self.make_executor()
		executor.snaptrade.account_information.get_all_account_positions.return_value = SimpleNamespace(
			body={"results": [
				{
					"instrument": {"kind": "stock", "symbol": "AAPL", "raw_symbol": "AAPL", "description": "Apple"},
					"units": "1.25", "price": "200", "cost_basis": "160",
				},
				{"instrument": {"kind": "option", "symbol": "AAPL 260101C"}, "units": "1"},
			]}
		)
		executor.snaptrade.account_information.get_user_account_balance.return_value = SimpleNamespace(
			body=[{"currency": {"code": "USD"}, "cash": 750.5}]
		)

		positions = executor.sync_portfolio_positions(portfolio)

		self.assertEqual(len(positions), 1)
		self.assertEqual(positions[0].quantity, Decimal("1.25"))
		self.assertEqual(positions[0].current_value, Decimal("250.00"))
		self.assertEqual(Position.objects.get(stock=sold).quantity, 0)
		portfolio.refresh_from_db()
		self.assertEqual(portfolio.current_cash, Decimal("750.50"))
		self.assertEqual(portfolio.total_value, Decimal("1000.50"))

	def test_executed_order_marks_trade_filled_and_updates_position(self):
		portfolio = make_connected_portfolio()
		stock = Stock.objects.create(ticker="MSFT")
		trade = Trade.objects.create(
			portfolio=portfolio, stock=stock, trade_type="BUY", quantity=0,
			status="SUBMITTED", external_order_id="broker-1",
		)
		executor = self.make_executor()
		executor.snaptrade.account_information.get_account_order.return_value = SimpleNamespace(
			body={"status": "EXECUTED", "filled_quantity": "0.5", "execution_price": "400"}
		)

		self.assertTrue(executor.update_trade_status(trade))

		trade.refresh_from_db()
		self.assertEqual(trade.status, "FILLED")
		self.assertIsNotNone(trade.filled_at)
		self.assertEqual(Position.objects.get(stock=stock).quantity, Decimal("0.5"))

	def test_connect_view_redirects_to_snaptrade_portal(self):
		portfolio = make_connected_portfolio()
		with patch("trading.views.get_trading_executor") as get_executor:
			get_executor.return_value.get_connection_url.return_value = "https://portal.example/"
			response = self.client.post(reverse("trading:connect_broker", args=[portfolio.pk]))

		self.assertRedirects(response, "https://portal.example/", fetch_redirect_response=False)
		redirect_url = get_executor.return_value.get_connection_url.call_args.args[1]
		self.assertIn(f"/snaptrade/success/?portfolio={portfolio.pk}", redirect_url)


class StrategyEngineTests(TestCase):
	@patch("trading.services.snaptrade_client.TradingExecutor")
	@patch("trading.services.momentum_calculator.get_massive_client")
	def test_factories_return_instances(self, _get_client, _executor):
		from trading.services.momentum_calculator import MomentumCalculator, get_momentum_calculator
		from trading.services.strategy_engine import MomentumTradingStrategy, get_strategy_engine

		portfolio = make_connected_portfolio()
		self.assertIsInstance(get_momentum_calculator(), MomentumCalculator)
		strategy = get_strategy_engine(portfolio)
		self.assertIsInstance(strategy, MomentumTradingStrategy)
		self.assertIs(strategy.portfolio, portfolio)

	@patch("trading.services.snaptrade_client.TradingExecutor")
	@patch("trading.services.momentum_calculator.get_massive_client")
	def test_failed_rebalance_is_recorded_as_failed(self, _get_client, _executor):
		from trading.models import RebalanceEvent
		from trading.services.strategy_engine import get_strategy_engine

		strategy = get_strategy_engine(make_connected_portfolio())
		strategy.momentum_calculator = Mock()
		strategy.momentum_calculator.update_stock_universe.side_effect = RuntimeError("boom")

		with self.assertRaises(RuntimeError):
			strategy.execute_rebalance(date(2026, 11, 2))

		event = RebalanceEvent.objects.get()
		self.assertEqual(event.execution_status, "FAILED")
		self.assertEqual(event.error_message, "boom")

	@patch("trading.services.momentum_calculator.get_massive_client")
	def test_default_universe_uses_sp500_large_caps(self, _get_client):
		from trading.services.momentum_calculator import MomentumCalculator

		stocks = MomentumCalculator().update_stock_universe()

		self.assertEqual(len(stocks), len(SP500_LARGE_CAPS))
		self.assertEqual(Stock.objects.get(ticker="AAPL").name, "Apple Inc.")


class MassiveFallbackTests(TestCase):
	def test_missing_prices_are_found_on_nearby_trading_days(self):
		from trading.services.massive_client import MassiveApiClient

		client = MassiveApiClient.__new__(MassiveApiClient)
		client._rate_limit = Mock()
		calculation_date = date(2026, 11, 2)
		twelve_months = calculation_date - timedelta(days=365)
		one_month = calculation_date - timedelta(days=30)

		def grouped(date, adjusted):
			if date == twelve_months + timedelta(days=1):
				return [SimpleNamespace(ticker="AAPL", close=100)]
			if date == one_month + timedelta(days=2):
				return [SimpleNamespace(ticker="AAPL", close=120)]
			return []

		client.client = SimpleNamespace(get_grouped_daily_aggs=grouped)

		result = client._handle_missing_data_fallback(
			{"AAPL": {"price_12m": None, "price_1m": None}}, ["AAPL"], calculation_date
		)

		self.assertEqual(result["AAPL"], {"price_12m": 100.0, "price_1m": 120.0})


class CashReserveTests(TestCase):
	def create_scores(self, count):
		for index in range(count):
			MomentumScore.objects.create(
				stock=Stock.objects.create(ticker=f"R{index}"),
				calculation_date=date(2026, 12, 3),
				momentum_score=Decimal(index),
				period_start=date(2025, 12, 3),
				period_end=date(2026, 11, 3),
			)

	def test_buy_signals_keep_five_percent_of_cash(self):
		from trading.services.strategy_engine import MomentumTradingStrategy

		portfolio = make_connected_portfolio(current_cash=Decimal("99469.99"))
		self.create_scores(10)  # top quintile = 2 titres

		buys, _ = MomentumTradingStrategy.generate_signals_from_scores(
			portfolio, date(2026, 12, 3)
		)

		self.assertEqual(len(buys), 2)
		self.assertEqual(portfolio.available_cash_for_trading(), Decimal("94496.49"))
		self.assertEqual({signal.target_value for signal in buys}, {Decimal("47248.24")})
		self.assertLessEqual(
			sum(signal.target_value for signal in buys), Decimal("99469.99") * Decimal("0.95")
		)

	@override_settings(CASH_RESERVE_RATIO="0.10")
	def test_reserve_ratio_is_configurable(self):
		portfolio = make_connected_portfolio(current_cash=Decimal("1000.00"))

		self.assertEqual(portfolio.available_cash_for_trading(), Decimal("900.00"))


@override_settings(SNAPTRADE_CLIENT_ID="client", SNAPTRADE_CLIENT_SECRET="secret")
class ClientOrderIdTests(TestCase):
	def make_signal(self):
		# Identifiant de compte au format UUID, comme les vrais comptes SnapTrade
		portfolio = make_connected_portfolio(
			snaptrade_user_id="momentum-portfolio-1",
			snaptrade_account_id="0f7a6c1e-2b4d-4e8f-9a1b-3c5d7e9f1a2b",
		)
		stock = Stock.objects.create(ticker="JNJ", name="Johnson & Johnson")
		return TradingSignal.objects.create(
			stock=stock,
			portfolio=portfolio,
			signal_date=date.today(),
			signal_type="BUY",
			target_value=Decimal("9449.64"),
		)

	def test_client_order_id_is_a_stable_uuid(self):
		import uuid
		from trading.services.snaptrade_client import TradingExecutor

		first = TradingExecutor.make_client_order_id("momentum-signal-122-1")

		self.assertEqual(str(uuid.UUID(first)), first)
		self.assertEqual(first, TradingExecutor.make_client_order_id("momentum-signal-122-1"))
		self.assertNotEqual(first, TradingExecutor.make_client_order_id("momentum-signal-123-1"))

	def test_real_sdk_accepts_generated_client_order_id(self):
		"""Le vrai SDK valide le format avant l'appel réseau : il ne doit plus le refuser."""
		from trading.services.snaptrade_client import TradingExecutor

		signal = self.make_signal()
		executor = TradingExecutor()
		api_client = executor.snaptrade.trading.api_client
		with patch.object(api_client, "call_api", side_effect=ConnectionError("network off")) as call_api:
			with self.assertRaisesRegex(RuntimeError, "could not be confirmed|order failed"):
				executor.execute_signal(signal)

		call_api.assert_called_once()  # la validation locale du SDK est passée

	def test_order_rejected_locally_leaves_no_trade_and_can_be_retried(self):
		from snaptrade_client.exceptions import SchemaValidationError
		from trading.services.snaptrade_client import TradingExecutor

		signal = self.make_signal()
		executor = TradingExecutor()
		executor.snaptrade = Mock()
		executor.snaptrade.trading.place_force_order.side_effect = SchemaValidationError([])

		with self.assertRaisesRegex(RuntimeError, "was not sent"):
			executor.execute_signal(signal)
		self.assertFalse(Trade.objects.exists())

		executor.snaptrade.trading.place_force_order.side_effect = None
		executor.snaptrade.trading.place_force_order.return_value = SimpleNamespace(
			body={"brokerage_order_id": "broker-9", "status": "PENDING"}
		)
		trade = executor.execute_signal(signal)

		self.assertEqual(trade.status, "SUBMITTED")
		self.assertEqual(Trade.objects.count(), 1)


@override_settings(SNAPTRADE_CLIENT_ID="client", SNAPTRADE_CLIENT_SECRET="secret")
class SnapTradeSdkCompatibilityTests(TestCase):
	def test_order_status_uses_older_sdk_method_when_needed(self):
		from trading.services.snaptrade_client import TradingExecutor

		portfolio = make_connected_portfolio()
		trade = Trade.objects.create(
			portfolio=portfolio, stock=Stock.objects.create(ticker="KO"), trade_type="BUY",
			quantity=0, status="SUBMITTED", external_order_id="broker-ko",
		)
		executor = TradingExecutor()
		executor.snaptrade = Mock()
		# SDK 13.0.x : pas de get_account_order, seulement get_user_account_order_detail
		executor.snaptrade.account_information = Mock(spec=["get_user_account_order_detail"])
		executor.snaptrade.account_information.get_user_account_order_detail.return_value = (
			SimpleNamespace(body={"status": "ACCEPTED", "filled_quantity": "0"})
		)

		self.assertTrue(executor.update_trade_status(trade))

		executor.snaptrade.account_information.get_user_account_order_detail.assert_called_once_with(
			account_id="snap-account",
			brokerage_order_id="broker-ko",
			user_id="snap-user",
			user_secret="user-secret",
		)
		trade.refresh_from_db()
		self.assertEqual(trade.status, "SUBMITTED")


class DisplayFormattingTests(TestCase):
	def test_french_number_formats(self):
		from trading.templatetags.desk import money, pct, plain_pct, qty, signed_money

		self.assertEqual(money(Decimal("99929.99")), "99 929,99 $")
		self.assertEqual(money(None), "—")
		self.assertEqual(signed_money(Decimal("-70")), "−70,00 $")
		self.assertEqual(pct(Decimal("1.2238")), "+122,4 %")
		self.assertEqual(pct(Decimal("-0.393")), "−39,3 %")
		self.assertEqual(plain_pct(Decimal("-13.21")), "−13,2 %")
		self.assertEqual(qty(Decimal("1.000000")), "1")
		self.assertEqual(qty(Decimal("23.547100")), "23,5471")

	def test_market_status_in_paris_time(self):
		from zoneinfo import ZoneInfo
		from trading.context_processors import market_status

		new_york = ZoneInfo("America/New_York")
		thursday_morning = datetime(2026, 12, 3, 7, 0, tzinfo=new_york)
		thursday_session = datetime(2026, 12, 3, 11, 0, tzinfo=new_york)
		friday_evening = datetime(2026, 12, 4, 17, 0, tzinfo=new_york)

		self.assertEqual(
			market_status(thursday_morning)["label"],
			"Bourse de New York fermée, ouverture aujourd’hui à 15:30",
		)
		self.assertTrue(market_status(thursday_session)["is_open"])
		self.assertIn("jusqu’à 22:00", market_status(thursday_session)["label"])
		self.assertIn("ouverture lundi à 15:30", market_status(friday_evening)["label"])

	def test_ladder_css_values_are_not_localized(self):
		"""En français, Django écrit 45,2 : les valeurs CSS doivent rester en 45.2."""
		stock = Stock.objects.create(ticker="AAA", name="Alpha")
		other = Stock.objects.create(ticker="BBB", name="Beta")
		for item, value in ((stock, "0.4521"), (other, "-0.10")):
			MomentumScore.objects.create(
				stock=item, calculation_date=date(2026, 12, 3), momentum_score=Decimal(value),
				rank=1, quintile=1, period_start=date(2025, 12, 3), period_end=date(2026, 11, 3),
			)

		html = self.client.get(reverse("trading:dashboard")).content.decode()

		self.assertIn("--h: 100.0%", html)
		self.assertNotRegex(html, r"--(h|up): \d+,\d")
		self.assertIn("AAA mène le classement avec +45,2", html)
