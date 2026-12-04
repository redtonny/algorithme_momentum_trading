from datetime import date

from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from portfolio.models import Portfolio
from portfolio.models import PerformanceMetric, Position, Trade
from trading.charts import MONTHS, compact_money, line_chart, percent
from trading.forms import PortfolioForm
from trading.models import MomentumScore, RebalanceEvent, Stock, TradingSignal
from trading.services.strategy_engine import MomentumTradingStrategy
from trading.services.momentum_calculator import MomentumCalculator
from trading.services.brokers import get_executor
from trading.services.snaptrade_client import get_trading_executor


def _held_stock_ids():
	"""Titres détenus (à l’achat ou à découvert) dans au moins un portefeuille actif."""
	return set(
		Position.objects.filter(portfolio__is_active=True)
		.exclude(quantity=0)
		.values_list("stock_id", flat=True)
	)


def _equity_scores():
	"""Le classement par quintile ne concerne que les actions."""
	return MomentumScore.objects.filter(stock__asset_class=Stock.EQUITY)


def _run_time_series(request, portfolio):
	"""Momentum absolu (MT5) : cours, tendance de chaque instrument, puis ordres."""
	strategy = MomentumTradingStrategy(portfolio)
	validation = strategy.validate_strategy_setup()
	if not validation["is_valid"]:
		messages.error(request, "Configuration incomplète : " + " ; ".join(validation["issues"]))
		return redirect(f"{request.path}?portfolio={portfolio.pk}")
	try:
		event = strategy.execute_rebalance(date.today())
	except Exception as error:
		messages.error(request, f"Le calcul a échoué : {error}")
	else:
		messages.success(
			request,
			f"Momentum absolu : {event.total_stocks_analyzed} instrument(s) analysé(s), "
			f"{event.buy_signals_generated} position(s) acheteuse(s), "
			f"{event.sell_signals_generated} vente(s) ou clôture(s).",
		)
	return redirect(f"{request.path}?portfolio={portfolio.pk}")


QUINTILE_ZONES = {1: "Zone d’achat", 5: "Zone de vente"}


def _momentum_ladder(scores):
	"""Échelle de momentum : une barre par titre, classés du plus fort au plus faible.

	La ligne zéro est placée proportionnellement à l'étendue des scores
	positifs et négatifs, pour que les barres restent comparables entre elles.
	"""
	scores = list(scores)
	if not scores:
		return None
	values = [score.momentum_score for score in scores]
	max_up = max((v for v in values if v > 0), default=0)
	max_down = max((-v for v in values if v < 0), default=0)
	span = (max_up + max_down) or 1
	held = _held_stock_ids()

	bars = []
	for index, score in enumerate(scores):
		value = score.momentum_score
		reference = max_up if value >= 0 else max_down
		bars.append(
			{
				"index": index,
				"ticker": score.stock.ticker,
				"name": score.stock.name,
				"score": value,
				"rank": score.rank or index + 1,
				"quintile": score.quintile or 3,
				"positive": value >= 0,
				"height": max(1.5, round(float(abs(value) / reference * 100), 1)) if reference else 1.5,
				"held": score.stock_id in held,
			}
		)

	segments = []
	for bar in bars:
		if segments and segments[-1]["quintile"] == bar["quintile"]:
			segments[-1]["count"] += 1
		else:
			segments.append(
				{
					"quintile": bar["quintile"],
					"count": 1,
					"label": QUINTILE_ZONES.get(bar["quintile"], f"Quintile {bar['quintile']}"),
				}
			)
	return {
		"bars": bars,
		"segments": segments,
		"count": len(bars),
		"up_share": round(float(max_up / span * 100), 2),
		"has_negative": max_down > 0,
	}


def dashboard(request):
	latest_score = _equity_scores().order_by("-calculation_date").first()
	latest_date = latest_score.calculation_date if latest_score else None
	top_scores = MomentumScore.objects.none()
	if latest_date:
		top_scores = (
			_equity_scores().filter(calculation_date=latest_date)
			.select_related("stock")
			.order_by("rank", "-momentum_score")[:5]
		)

	ladder_scores = (
		_equity_scores().filter(calculation_date=latest_date)
		.select_related("stock")
		.order_by("-momentum_score", "stock__ticker")
		if latest_date
		else []
	)
	ladder = _momentum_ladder(ladder_scores)
	portfolios = list(Portfolio.objects.filter(is_active=True))
	for portfolio in portfolios:
		total = portfolio.total_value or 0
		portfolio.invested_share = (
			round((total - portfolio.current_cash) / total * 100, 1) if total else 0
		)

	context = {
		"active_stock_count": Stock.objects.filter(is_active=True).count(),
		"portfolio_count": len(portfolios),
		"portfolios": portfolios,
		"latest_score_date": latest_date,
		"top_scores": top_scores,
		"ladder": ladder,
		"leader": ladder["bars"][0] if ladder else None,
		"laggard": ladder["bars"][-1] if ladder else None,
		"buy_zone": [bar for bar in ladder["bars"] if bar["quintile"] == 1] if ladder else [],
		"sell_zone": [bar for bar in ladder["bars"] if bar["quintile"] == 5] if ladder else [],
		"latest_signals": TradingSignal.objects.select_related("stock", "portfolio")[:8],
		"latest_rebalance": RebalanceEvent.objects.order_by("-created_at").first(),
	}
	return render(request, "trading/dashboard.html", context)


def momentum_scores(request):
	latest_score = _equity_scores().order_by("-calculation_date").first()
	selected_date = latest_score.calculation_date if latest_score else None
	date_filter = request.GET.get("date", "")
	if date_filter:
		try:
			selected_date = date.fromisoformat(date_filter)
		except ValueError:
			messages.error(request, "La date demandée n’est pas valide.")

	scores = MomentumScore.objects.none()
	if selected_date:
		scores = (
			_equity_scores().filter(calculation_date=selected_date)
			.select_related("stock")
			.order_by("rank", "-momentum_score")
		)
	top_scores = scores.order_by("-momentum_score", "stock__ticker")[:10]
	bottom_scores = scores.order_by("momentum_score", "stock__ticker")[:10]
	held = _held_stock_ids()
	ranked = list(scores.order_by("-momentum_score", "stock__ticker"))
	for score in ranked:
		score.is_held = score.stock_id in held
	available_dates = (
		_equity_scores().order_by("-calculation_date")
		.values_list("calculation_date", flat=True)
		.distinct()[:30]
	)
	return render(
		request,
		"trading/momentum_scores.html",
		{
			"scores": scores,
			"ranked": ranked,
			"ladder": _momentum_ladder(ranked),
			"available_dates": available_dates,
			"top_scores": top_scores,
			"bottom_scores": bottom_scores,
			"selected_date": selected_date,
		},
	)


def trading_signals(request):
	selected_type = request.GET.get("type", "")
	selected_portfolio = request.GET.get("portfolio", "")
	if request.method == "POST":
		portfolio = Portfolio.objects.filter(
			pk=request.POST.get("portfolio"), is_active=True
		).first()
		if portfolio is None:
			messages.error(request, "Sélectionne un portefeuille actif.")
		elif portfolio.is_time_series:
			return _run_time_series(request, portfolio)
		else:
			tickers = list(
				dict.fromkeys(
					ticker.strip().upper()
					for ticker in request.POST.get("tickers", "").split(",")
					if ticker.strip()
				)
			)
			invalid_tickers = [
				ticker for ticker in tickers
				if len(ticker) > 10
				or not ticker.replace(".", "").replace("-", "").isalnum()
			]
			if invalid_tickers:
				messages.error(
					request,
					"Ticker(s) invalide(s) : " + ", ".join(invalid_tickers),
				)
			else:
				if tickers:
					stocks = []
					for ticker in tickers:
						stock, _ = Stock.objects.get_or_create(
							ticker=ticker,
							defaults={"name": ticker, "is_active": True},
						)
						if not stock.is_active:
							stock.is_active = True
							stock.save(update_fields=["is_active"])
						stocks.append(stock)
				else:
					stocks = list(Stock.objects.filter(is_active=True, asset_class=Stock.EQUITY))

				if not stocks:
					messages.error(
						request,
						"Aucun titre actif. Saisis des tickers, par exemple AAPL, MSFT, NVDA.",
					)
				else:
					calculation_date = date.today()
					try:
						scores = MomentumCalculator().calculate_momentum_scores_bulk(
							stock_list=stocks,
							calculation_date=calculation_date,
						)
						if not scores:
							raise ValueError("Aucun score momentum n’a pu être calculé.")
						buys, sells = MomentumTradingStrategy.generate_signals_from_scores(
							portfolio, calculation_date
						)
					except Exception as error:
						messages.error(
							request,
							f"Le calcul a échoué : {error}",
						)
					else:
						executed = 0
						order_errors = []
						executor = get_executor(portfolio)
						for signal in [*sells, *buys]:
							if signal.is_executed:
								continue
							try:
								executor.execute_signal(signal)
								executed += 1
							except (ValueError, RuntimeError) as error:
								order_errors.append(str(error))

						if executed:
							messages.success(
								request,
								f"Calcul terminé : {len(scores)} score(s), "
								f"{executed} ordre(s) transmis au courtier "
								f"({len(buys)} achat(s), {len(sells)} vente(s) proposés).",
							)
						if order_errors:
							messages.error(
								request,
								"Certains ordres n’ont pas pu être confirmés : "
								+ " ; ".join(order_errors),
							)
						if not executed and not order_errors:
							messages.info(
								request,
								f"Calcul terminé : {len(scores)} score(s). "
								"Aucun ordre à transmettre pour ce portefeuille.",
							)
						return redirect(f"{request.path}?portfolio={portfolio.pk}")

	signals = TradingSignal.objects.select_related(
		"stock", "momemtum_score", "portfolio"
	)
	if selected_portfolio:
		signals = signals.filter(portfolio_id=selected_portfolio)
	if selected_type in {choice[0] for choice in TradingSignal.SIGNAL_TYPES}:
		signals = signals.filter(signal_type=selected_type)
	return render(
		request,
		"trading/trading_signals.html",
		{
			"signals": signals,
			"selected_type": selected_type,
			"selected_portfolio": selected_portfolio,
			"portfolios": Portfolio.objects.filter(is_active=True),
			"latest_score_date": _equity_scores().order_by(
				"-calculation_date"
			).values_list("calculation_date", flat=True).first(),
		},
	)


def portfolio_list(request):
	portfolios = Portfolio.objects.filter(is_active=True).prefetch_related("positions")
	return render(request, "trading/portfolio_list.html", {"portfolios": portfolios})


def portfolio_detail(request, portfolio_id):
	portfolio = get_object_or_404(Portfolio, pk=portfolio_id)
	positions = list(
		Position.objects.filter(portfolio=portfolio).exclude(quantity=0).select_related("stock")
	)
	total = portfolio.total_value or 0
	for position in positions:
		position.weight = round(abs(position.current_value) / total * 100, 1) if total else 0
	cash_weight = round(max(portfolio.current_cash, 0) / total * 100, 1) if total else 0
	trades = list(Trade.objects.filter(portfolio=portfolio).select_related("stock")[:12])
	latest_performance = PerformanceMetric.objects.filter(portfolio=portfolio).first()
	return render(
		request,
		"trading/portfolio_detail.html",
		{
			"portfolio": portfolio,
			"positions": positions,
			"trades": trades,
			"latest_performance": latest_performance,
			"cash_weight": cash_weight,
			"invested_value": (portfolio.total_value or 0) - (portfolio.current_cash or 0),
			"open_orders": sum(
				1 for trade in trades if trade.status in {"PENDING", "SUBMITTED", "PARTIALLY_FILLED"}
			),
		},
	)


def create_portfolio(request):
	form = PortfolioForm(request.POST or None)
	if request.method == "POST" and form.is_valid():
		form.save()
		messages.success(request, "Le portefeuille a été créé.")
		return redirect("trading:portfolio_list")
	return render(request, "trading/create_portfolio.html", {"form": form})


def delete_portfolio(request, portfolio_id):
	portfolio = get_object_or_404(Portfolio, pk=portfolio_id)
	if request.method == "POST":
		portfolio.delete()
		messages.success(request, "Le portefeuille a été supprimé.")
		return redirect("trading:portfolio_list")
	return render(
		request, "trading/delete_portfolio.html", {"portfolio": portfolio}
	)


@require_POST
def connect_broker(request, portfolio_id):
	"""Ouvre le portail SnapTrade pour relier un compte Alpaca (paper) au portefeuille."""
	portfolio = get_object_or_404(Portfolio, pk=portfolio_id)
	if portfolio.uses_mt5:
		messages.info(request, "Ce portefeuille utilise le compte MT5 configuré dans .env.")
		return redirect("trading:portfolio_detail", portfolio_id=portfolio.pk)
	redirect_url = request.build_absolute_uri(
		f"{reverse('trading:snaptrade_success')}?portfolio={portfolio.pk}"
	)
	try:
		portal_url = get_trading_executor().get_connection_url(portfolio, redirect_url)
	except Exception as error:
		messages.error(request, f"Connexion SnapTrade impossible : {error}")
		return redirect("trading:portfolio_detail", portfolio_id=portfolio.pk)
	return redirect(portal_url)


def snaptrade_success(request):
	"""Retour du portail SnapTrade : on rattache le compte puis on synchronise."""
	portfolio = Portfolio.objects.filter(pk=request.GET.get("portfolio")).first()
	if portfolio is not None:
		executor = get_trading_executor()
		try:
			executor.link_account(portfolio)
			executor.sync_portfolio_positions(portfolio)
		except Exception as error:
			messages.error(request, f"Le compte n’a pas pu être rattaché : {error}")
		else:
			messages.success(request, "Compte courtier connecté et synchronisé.")
	return render(
		request, "trading/snaptrade_success.html", {"portfolio": portfolio}
	)


@require_POST
def sync_portfolio(request, portfolio_id):
	"""Met à jour les ordres ouverts, les positions et les liquidités depuis le courtier."""
	portfolio = get_object_or_404(Portfolio, pk=portfolio_id)
	executor = get_executor(portfolio)
	try:
		updated_trades = executor.refresh_open_trades(portfolio)
		positions = executor.sync_portfolio_positions(portfolio)
	except Exception as error:
		messages.error(request, f"Synchronisation impossible : {error}")
	else:
		messages.success(
			request,
			f"Synchronisé : {len(positions)} position(s), "
			f"{updated_trades} ordre(s) mis à jour.",
		)
	return redirect("trading:portfolio_detail", portfolio_id=portfolio.pk)


BACKTEST_METRICS = [
	("cagr", "Rendement annuel", "signed"),
	("volatility", "Volatilité annuelle", "plain"),
	("sharpe", "Ratio de Sharpe", "ratio"),
	("max_drawdown", "Pire baisse", "signed"),
	("positive_months", "Mois gagnants", "share"),
]


def _metric_text(kind, value):
	if value is None:
		return "—"
	if kind == "ratio":
		return f"{value:.2f}".replace(".", ",").replace("-", "−")
	if kind == "share":
		return percent(value)
	text = percent(value, 1)
	return f"+{text}" if kind == "signed" and value > 0 else text


def _drawdowns(values):
	peak, result = float("-inf"), []
	for value in values:
		peak = max(peak, value)
		result.append(value / peak - 1 if peak > 0 else 0.0)
	return result


def _day_label(day):
	return f"{day.day} {MONTHS[day.month - 1]} {day.year}"


def portfolio_backtest(request, portfolio_id):
	"""Résultats du dernier backtest du portefeuille, et relance à la demande."""
	portfolio = get_object_or_404(Portfolio, pk=portfolio_id)
	if request.method == "POST":
		from trading.services.backtest_runner import perform_backtest

		try:
			# Les cours MT5 se chargent en quelques secondes ; ceux de Massive (actions)
			# prennent plusieurs minutes : la page réutilise ceux déjà en base.
			perform_backtest(portfolio, fetch=portfolio.uses_mt5)
		except Exception as error:
			messages.error(request, f"Backtest impossible : {error}")
		else:
			messages.success(request, "Backtest terminé.")
		return redirect("trading:portfolio_backtest", portfolio_id=portfolio.pk)

	run = portfolio.backtests.first()
	context = {"portfolio": portfolio, "run": run}
	if run and len(run.curve) >= 2:
		dates = [date.fromisoformat(point[0]) for point in run.curve]
		strategy = [point[1] for point in run.curve]
		reference = [point[2] for point in run.curve]
		strategy_dd, reference_dd = _drawdowns(strategy), _drawdowns(reference)
		value_chart = line_chart(
			dates,
			[
				{"key": "strategy", "label": "Stratégie", "values": strategy},
				{"key": "reference", "label": "Référence", "values": reference},
			],
			compact_money,
			compact_money,
		)
		drawdown_chart = line_chart(
			dates,
			[
				{"key": "strategy", "label": "Stratégie", "values": strategy_dd},
				{"key": "reference", "label": "Référence", "values": reference_dd},
			],
			percent,
			lambda value: percent(value, 1),
		)

		month_ends = {}
		for day, s_value, r_value in zip(dates, strategy, reference):
			month_ends[(day.year, day.month)] = (s_value, r_value)
		monthly, previous = [], (strategy[0], reference[0])
		for (year, month), (s_value, r_value) in month_ends.items():
			monthly.append(
				{
					"label": f"{MONTHS[month - 1]} {year}",
					"strategy": s_value,
					"strategy_change": s_value / previous[0] - 1 if previous[0] else 0,
					"reference": r_value,
					"reference_change": r_value / previous[1] - 1 if previous[1] else 0,
				}
			)
			previous = (s_value, r_value)

		context.update(
			{
				"value_chart": value_chart,
				"drawdown_chart": drawdown_chart,
				"chart_points": {
					"xs": value_chart["xs"],
					"rows": [
						[
							_day_label(day),
							compact_money(s_value) if s_value >= 10_000 else f"{s_value:,.0f} $".replace(",", " "),
							compact_money(r_value) if r_value >= 10_000 else f"{r_value:,.0f} $".replace(",", " "),
							percent(s_dd, 1),
							percent(r_dd, 1),
						]
						for day, s_value, r_value, s_dd, r_dd in zip(dates, strategy, reference, strategy_dd, reference_dd)
					],
				},
				"metric_rows": [
					{
						"label": label,
						"strategy": _metric_text(kind, run.metrics.get(key)),
						"reference": _metric_text(kind, run.benchmark_metrics.get(key)),
					}
					for key, label, kind in BACKTEST_METRICS
				],
				"monthly": list(reversed(monthly)),
				"years": round((dates[-1] - dates[0]).days / 365.25, 1),
			}
		)
	return render(request, "trading/portfolio_backtest.html", context)
