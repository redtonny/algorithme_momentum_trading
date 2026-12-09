"""Backtest des deux stratégies momentum, avec les mêmes règles que l'application.

- Momentum relatif (Roger01) : chaque mois, classement par quintile ; achat à
  parts égales des titres du 1er quintile non détenus (liquidités disponibles
  moins la réserve, calculées avant les ventes), vente des titres détenus
  tombés dans le 5e quintile.
- Momentum absolu (MT5) : chaque mois, exposition cible par instrument selon
  le signe de sa tendance 12 mois (hors dernier mois), avec la taille de
  position du portefeuille et l'arrondi au lot minimum.

Le score est celui du calcul en production : (prix il y a 30 jours − prix il y a
365 jours) / prix il y a 365 jours, chaque prix étant pris au plus près dans une
fenêtre de 7 jours. Les dividendes et les frais de financement (swap) ne sont pas
pris en compte ; un coût de transaction fixe (en points de base) l'est.

Devises : le signal se calcule sur le cours coté (USDJPY en yens), mais les gains
et l'exposition sont convertis dans la devise du compte avec ``fx`` (valeur d'une
unité de la devise de cotation en devise du compte, jour par jour).
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Dict, List, Optional

import numpy as np
import pandas as pd

TRADING_DAYS = 252


@dataclass
class BacktestConfig:
    strategy: str  # "TIME_SERIES" ou "CROSS_SECTIONAL"
    initial_capital: float = 100_000.0
    reserve_ratio: float = 0.05
    position_size_percent: Optional[float] = None
    allow_short: bool = False
    cost_bps: float = 2.0
    # Plus petit incrément de quantité négociable par instrument (ex. 1 once d'or,
    # 1 000 GBP) ; absent = quantités fractionnaires (actions Alpaca).
    unit_step: Dict[str, float] = field(default_factory=dict)
    lookback_days: int = 365
    skip_days: int = 30
    tolerance_days: int = 7


@dataclass
class BacktestResult:
    equity: pd.Series
    benchmark: pd.Series
    metrics: Dict[str, float]
    benchmark_metrics: Dict[str, float]
    rebalances: int
    trades: int
    costs: float
    exposure: pd.Series
    notes: List[str] = field(default_factory=list)


def _price_near(series: pd.Series, target, tolerance_days: int) -> Optional[float]:
    """Prix le plus proche de la date visée, dans la fenêtre de tolérance (comme en production)."""
    window = series.loc[target - timedelta(days=tolerance_days): target + timedelta(days=tolerance_days)].dropna()
    if window.empty:
        return None
    distances = np.abs((window.index - target).days)
    return float(window.iloc[int(np.argmin(distances))])


def momentum_scores(prices: pd.DataFrame, when, config: BacktestConfig) -> Dict[str, float]:
    scores = {}
    for ticker in prices.columns:
        old = _price_near(prices[ticker], when - timedelta(days=config.lookback_days), config.tolerance_days)
        recent = _price_near(prices[ticker], when - timedelta(days=config.skip_days), config.tolerance_days)
        if old and recent and old > 0:
            scores[ticker] = (recent - old) / old
    return scores


def rebalance_dates(index: pd.DatetimeIndex, first_possible) -> List[pd.Timestamp]:
    """Premier jour de cotation de chaque mois, à partir du premier mois calculable."""
    days = pd.Series(index, index=index)
    firsts = days.groupby([index.year, index.month]).min()
    return [day for day in firsts if day >= first_possible]


def _round_units(units: float, step: Optional[float]) -> float:
    if not step:
        return units
    return math.copysign(math.floor(abs(units) / step + 1e-9) * step, units)


def performance(equity: pd.Series) -> Dict[str, float]:
    equity = equity.dropna()
    if len(equity) < 2 or equity.iloc[0] <= 0:
        return {}
    returns = equity.pct_change().dropna()
    days = max((equity.index[-1] - equity.index[0]).days, 1)
    total = equity.iloc[-1] / equity.iloc[0] - 1
    volatility = float(returns.std() * math.sqrt(TRADING_DAYS)) if len(returns) > 1 else 0.0
    sharpe = (
        float(returns.mean() / returns.std() * math.sqrt(TRADING_DAYS))
        if len(returns) > 1 and returns.std() > 0
        else 0.0
    )
    drawdown = equity / equity.cummax() - 1
    monthly = equity.resample("ME").last().pct_change().dropna()
    return {
        "total_return": float(total),
        "cagr": float((1 + total) ** (365.25 / days) - 1),
        "volatility": volatility,
        "sharpe": sharpe,
        "max_drawdown": float(drawdown.min()),
        "positive_months": float((monthly > 0).mean()) if len(monthly) else 0.0,
        "months": int(len(monthly)),
    }


def run_backtest(
    prices: pd.DataFrame, config: BacktestConfig, fx: Optional[pd.DataFrame] = None
) -> BacktestResult:
    """Rejoue la stratégie jour par jour sur un tableau de clôtures (dates × tickers).

    fx : même forme que prices, taux devise de cotation -> devise du compte
    (absent = tout est coté dans la devise du compte).
    """
    prices = prices.sort_index().astype(float)
    prices = prices.loc[:, prices.notna().any()].dropna(how="all")
    if prices.empty:
        raise ValueError("Aucun historique de prix pour ce backtest.")

    first_possible = prices.index[0] + timedelta(days=config.lookback_days + config.tolerance_days)
    schedule = set(rebalance_dates(prices.index, first_possible))
    if not schedule:
        raise ValueError(
            "Historique trop court : il faut plus de 12 mois de cours pour un premier rééquilibrage."
        )
    start = min(schedule)
    marks = prices.ffill().loc[start:]
    rates = pd.DataFrame(1.0, index=prices.index, columns=prices.columns)
    if fx is not None:
        rates.update(fx.reindex(prices.index).ffill().bfill().reindex(columns=prices.columns))
    rates = rates.loc[start:]

    # Comptabilité de type CFD : l'équité varie du gain de chaque position, calculé
    # dans la devise de cotation puis converti ; « liquidités » = équité − positions.
    equity_value = float(config.initial_capital)
    units: Dict[str, float] = {}
    cost_rate = config.cost_bps / 10_000
    trades = 0
    costs = 0.0
    equity_points, exposure_points = [], []

    def trade(ticker: str, delta_units: float, unit_value: float) -> None:
        nonlocal equity_value, trades, costs
        if not delta_units:
            return
        fee = abs(delta_units * unit_value) * cost_rate
        equity_value -= fee
        costs += fee
        trades += 1
        units[ticker] = units.get(ticker, 0.0) + delta_units

    previous = None
    for day, row in marks.iterrows():
        fx_row = rates.loc[day]
        # Valeur d'une unité de chaque instrument, en devise du compte.
        value = {t: row[t] * fx_row[t] for t in prices.columns}
        if previous is not None:
            equity_value += sum(
                q * (row[t] - previous[t]) * fx_row[t]
                for t, q in units.items()
                if q and not np.isnan(row[t]) and not np.isnan(previous[t])
            )
        previous = row

        if day in schedule:
            scores = momentum_scores(prices.loc[:day], day, config)
            equity_now = equity_value
            if config.strategy == "TIME_SERIES":
                tradable = [t for t in prices.columns if not np.isnan(row[t])]
                count = len(prices.columns)
                equal_share = max(equity_now, 0) * (1 - config.reserve_ratio) / count
                if config.position_size_percent:
                    budget = min(max(equity_now, 0) * config.position_size_percent / 100, equal_share)
                else:
                    budget = equal_share
                for ticker in tradable:
                    score = scores.get(ticker)
                    if score is None:
                        continue
                    direction = 1 if score > 0 else (-1 if score < 0 and config.allow_short else 0)
                    target = _round_units(direction * budget / value[ticker], config.unit_step.get(ticker))
                    trade(ticker, target - units.get(ticker, 0.0), value[ticker])
            else:
                ranked = sorted(scores.items(), key=lambda item: (-item[1], item[0]))
                total = len(ranked)
                quintile = {ticker: min(5, index * 5 // total + 1) for index, (ticker, _) in enumerate(ranked)}
                held = {t for t, q in units.items() if q > 0}
                buys = [t for t, q in quintile.items() if q == 1 and t not in held and not np.isnan(row[t])]
                sells = [t for t in held if quintile.get(t) == 5]
                cash = equity_value - sum(q * value[t] for t, q in units.items() if not np.isnan(value[t]))
                allocation = max(cash, 0) * (1 - config.reserve_ratio) / len(buys) if buys else 0.0
                for ticker in sells:
                    trade(ticker, -units[ticker], value[ticker])
                for ticker in buys:
                    trade(ticker, allocation / value[ticker], value[ticker])

        gross = sum(abs(q * value[t]) for t, q in units.items() if not np.isnan(value[t]))
        equity_points.append(equity_value)
        exposure_points.append(gross / equity_value if equity_value > 0 else 0.0)

    equity = pd.Series(equity_points, index=marks.index, name="strategie")
    exposure = pd.Series(exposure_points, index=marks.index, name="exposition")

    # Référence : univers entier à parts égales, entièrement investi (rééquilibré chaque
    # jour) ; un instrument dont l'historique commence plus tard entre à cette date.
    # Rendement quotidien en devise du compte : gain coté converti / valeur de la veille.
    quoted = prices.loc[start:]
    instrument_returns = (quoted.diff() * rates) / (quoted.shift() * rates.shift())
    daily_returns = instrument_returns.mean(axis=1, skipna=True).fillna(0)
    benchmark = (1 + daily_returns).cumprod() * config.initial_capital
    benchmark.name = "reference"

    notes = []
    if len(schedule) < 24:
        notes.append(
            f"Seulement {len(schedule)} rééquilibrages : l'échantillon est trop court pour "
            "des conclusions solides."
        )
    return BacktestResult(
        equity=equity,
        benchmark=benchmark,
        metrics=performance(equity),
        benchmark_metrics=performance(benchmark),
        rebalances=len(schedule),
        trades=trades,
        costs=costs,
        exposure=exposure,
        notes=notes,
    )
