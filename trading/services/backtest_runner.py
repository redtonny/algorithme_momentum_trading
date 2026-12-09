"""Prépare les données d'un portefeuille, lance le backtest et enregistre le résultat."""
from __future__ import annotations

import logging
from datetime import timedelta
from decimal import Decimal
from typing import Callable, Optional

import pandas as pd
from django.utils import timezone

from portfolio.models import Portfolio
from trading.models import BacktestRun, PriceData, Stock
from trading.services.backtest import BacktestConfig, run_backtest

logger = logging.getLogger(__name__)

DEFAULT_YEARS = {Portfolio.TIME_SERIES: 10, Portfolio.CROSS_SECTIONAL: 2}
ACCOUNT_CURRENCY = "USD"


def load_prices(stocks, since) -> pd.DataFrame:
    rows = PriceData.objects.filter(stock__in=stocks, date__gte=since).values_list(
        "date", "stock__ticker", "close"
    )
    frame = pd.DataFrame.from_records(list(rows), columns=["date", "ticker", "close"])
    if frame.empty:
        return pd.DataFrame()
    frame["date"] = pd.to_datetime(frame["date"])
    frame["close"] = frame["close"].astype(float)
    return frame.pivot_table(index="date", columns="ticker", values="close", aggfunc="last")


def _universe(portfolio: Portfolio):
    if portfolio.is_time_series:
        return list(portfolio.instruments.all())
    from trading.services.momentum_universe import SP500_LARGE_CAPS

    return list(Stock.objects.filter(ticker__in=SP500_LARGE_CAPS, asset_class=Stock.EQUITY))


def _conversion_stocks(stocks) -> dict:
    """Devise de cotation -> (paire en base, inversée ?) pour la convertir en USD.

    JPY -> (USDJPY, True) : 1 JPY = 1 / USDJPY dollar.
    """
    pairs = {}
    for currency in {stock.quote_currency for stock in stocks} - {ACCOUNT_CURRENCY}:
        for ticker, inverse in ((f"{ACCOUNT_CURRENCY}{currency}", True), (f"{currency}{ACCOUNT_CURRENCY}", False)):
            stock = Stock.objects.filter(ticker=ticker).first()
            if stock is not None:
                pairs[currency] = (stock, inverse)
                break
        else:
            raise ValueError(
                f"Instrument coté en {currency} : enregistre d'abord la paire "
                f"{ACCOUNT_CURRENCY}{currency} (python manage.py mt5_check "
                f"{ACCOUNT_CURRENCY}{currency} --save) pour convertir les gains en dollars."
            )
    return pairs


def conversion_rates(prices: pd.DataFrame, stocks, pairs, since) -> Optional[pd.DataFrame]:
    """Taux devise de cotation -> USD, par instrument et par jour."""
    if not pairs:
        return None
    by_ticker = {stock.ticker: stock for stock in stocks}
    quotes = load_prices([stock for stock, _ in pairs.values()], since)
    fx = pd.DataFrame(1.0, index=prices.index, columns=prices.columns)
    for ticker in prices.columns:
        currency = by_ticker[ticker].quote_currency
        if currency not in pairs:
            continue
        stock, inverse = pairs[currency]
        if stock.ticker not in quotes.columns:
            raise ValueError(f"Aucun cours {stock.ticker} pour convertir {ticker} en dollars.")
        series = quotes[stock.ticker].reindex(prices.index.union(quotes.index)).ffill().bfill()
        series = series.reindex(prices.index)
        fx[ticker] = 1 / series if inverse else series
    return fx


def _fetch_mt5(portfolio, stocks, days_back, say) -> dict:
    from trading.services.mt5_client import get_mt5_executor

    unit_step = {}
    executor = get_mt5_executor()
    try:
        executor.connect(portfolio)
        for stock in stocks:
            info = executor.symbol_info(stock)
            added = executor.import_daily_prices(stock, days_back=days_back)
            unit_step[stock.ticker] = float(info.volume_step) * float(info.trade_contract_size)
            say(f"{stock.ticker} : {added} nouveaux cours journaliers depuis MT5")
        for stock, _ in _conversion_stocks(stocks).values():
            if stock not in stocks:
                added = executor.import_daily_prices(stock, days_back=days_back)
                say(f"{stock.ticker} (conversion en dollars) : {added} nouveaux cours depuis MT5")
    finally:
        executor.shutdown()
    return unit_step


def _fetch_massive(stocks, since, days_back, say) -> None:
    from trading.services.momentum_calculator import get_momentum_calculator

    calculator = get_momentum_calculator()
    missing = [s for s in stocks if s.price_data.filter(date__gte=since).count() < 200]
    if missing:
        say(f"{len(missing)} action(s) à charger depuis Massive (5 requêtes par minute, patience)…")
    for index, stock in enumerate(missing, 1):
        added = calculator.backfill_price_data(stock, days_back=days_back)
        say(f"  [{index}/{len(missing)}] {stock.ticker} : {added} cours")


def perform_backtest(
    portfolio: Portfolio,
    years: Optional[int] = None,
    fetch: bool = True,
    cost_bps: float = 2.0,
    say: Callable[[str], None] = logger.info,
) -> BacktestRun:
    years = years or DEFAULT_YEARS[portfolio.strategy]
    days_back = years * 365 + 400
    since = timezone.now().date() - timedelta(days=days_back)
    stocks = _universe(portfolio)
    if not stocks:
        raise ValueError("Aucun instrument à tester pour ce portefeuille.")

    unit_step = {}
    if fetch and portfolio.uses_mt5:
        unit_step = _fetch_mt5(portfolio, stocks, days_back, say)
    elif fetch:
        _fetch_massive(stocks, since, days_back, say)

    prices = load_prices(stocks, since)
    fx = conversion_rates(prices, stocks, _conversion_stocks(stocks), since) if not prices.empty else None
    capital = float(portfolio.total_value or portfolio.initial_cash or 100_000)
    config = BacktestConfig(
        strategy=portfolio.strategy,
        initial_capital=capital,
        reserve_ratio=float(Portfolio.cash_reserve_ratio()),
        position_size_percent=float(portfolio.position_size_percent) if portfolio.position_size_percent else None,
        allow_short=portfolio.allow_short,
        cost_bps=cost_bps,
        unit_step=unit_step,
    )
    result = run_backtest(prices, config, fx)

    notes = list(result.notes)
    first_day = result.equity.index[0]
    for ticker in prices.columns:
        begins = prices[ticker].first_valid_index()
        if begins is not None and begins > first_day + pd.Timedelta(days=30):
            notes.append(
                f"{ticker} : historique disponible seulement depuis le {begins:%d/%m/%Y} "
                "chez le fournisseur de données."
            )
    if portfolio.uses_mt5 and not unit_step:
        notes.append("Lots non arrondis : relance avec MT5 ouvert pour appliquer le lot minimum.")
    if not portfolio.is_time_series:
        notes.append(
            "Univers = les 50 grandes capitalisations actuelles : les titres sortis de l'indice "
            "sont absents (biais du survivant), ce qui flatte un peu les résultats."
        )
        notes.append("Dividendes non inclus, pour la stratégie comme pour la référence.")
    else:
        notes.append("Frais de financement (swap) des positions gardées la nuit non inclus.")

    curve = [
        [day.date().isoformat(), round(value, 2), round(result.benchmark.loc[day], 2), round(result.exposure.loc[day], 4)]
        for day, value in result.equity.items()
    ]
    return BacktestRun.objects.create(
        portfolio=portfolio,
        start_date=result.equity.index[0].date(),
        end_date=result.equity.index[-1].date(),
        parameters={
            "strategy": portfolio.strategy,
            "years_requested": years,
            "initial_capital": round(capital, 2),
            "position_size_percent": config.position_size_percent,
            "reserve_ratio": config.reserve_ratio,
            "allow_short": config.allow_short,
            "cost_bps": cost_bps,
            "instruments": sorted(prices.columns.tolist()),
            "unit_step": unit_step,
        },
        metrics=result.metrics,
        benchmark_metrics=result.benchmark_metrics,
        rebalances=result.rebalances,
        trades=result.trades,
        costs=Decimal(str(round(result.costs, 2))),
        curve=curve,
        notes=notes,
    )
