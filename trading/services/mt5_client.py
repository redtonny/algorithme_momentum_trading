"""Exécution des ordres sur MetaTrader 5 (Exness).

Le package officiel ``MetaTrader5`` pilote le terminal MT5 installé sur la même
machine Windows : le terminal doit être ouvert, connecté au compte, et le bouton
« Algo Trading » activé.

Principe : chaque signal porte une exposition cible signée, en devise du compte
(positive = achat, négative = vente à découvert, 0 = aucune position).
L'exécuteur compare cette cible au volume net déjà ouvert sur le symbole et
n'envoie que la différence. Relancer un signal ne double donc jamais une position.
"""
from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta, timezone as dt_timezone
from decimal import ROUND_DOWN, Decimal
from typing import List, Optional

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from portfolio.models import Portfolio, Position, Trade
from trading.models import PriceData, Stock, TradingSignal

logger = logging.getLogger(__name__)

# Masques de symbol_info().filling_mode : non exportés par le package Python.
SYMBOL_FILLING_FOK = 1
SYMBOL_FILLING_IOC = 2

ACCOUNT_TRADE_MODE_DEMO = 0
ACCOUNT_TRADE_MODE_CONTEST = 1
ACCOUNT_TRADE_MODE_REAL = 2
TRADE_MODE_LABELS = {
    ACCOUNT_TRADE_MODE_DEMO: "démo",
    ACCOUNT_TRADE_MODE_CONTEST: "concours",
    ACCOUNT_TRADE_MODE_REAL: "réel",
}

RETCODE_PLACED = 10008
RETCODE_DONE = 10009
RETCODE_DONE_PARTIAL = 10010
RETCODE_MESSAGES = {
    10004: "le prix a changé (requote), réessaie",
    10006: "ordre rejeté par le serveur",
    10013: "requête invalide",
    10014: "volume invalide",
    10015: "prix invalide",
    10016: "stops invalides",
    10017: "trading désactivé sur ce symbole ou ce compte",
    10018: "marché fermé",
    10019: "fonds insuffisants",
    10021: "aucune cotation disponible",
    10024: "trop de requêtes",
    10027: "trading algorithmique désactivé dans le terminal (bouton « Algo Trading »)",
    10030: "mode de remplissage non accepté pour ce symbole",
}

POSITION_TYPE_BUY = 0


def _load_mt5():
    try:
        import MetaTrader5 as mt5
    except ImportError as error:  # pragma: no cover - dépend de la machine
        raise RuntimeError(
            "Le package MetaTrader5 n'est pas installé "
            "(pip install MetaTrader5, disponible uniquement sous Windows)."
        ) from error
    return mt5


def _dec(value) -> Decimal:
    return Decimal(str(value))


def _fr(amount: Decimal) -> str:
    """1270.5 -> « 1 270,50 »"""
    return f"{amount:,.2f}".replace(",", " ").replace(".", ",")


def _as_utc_datetime(value) -> datetime:
    """Date ou datetime -> datetime UTC, comme l'attend copy_rates_range."""
    if isinstance(value, datetime):
        if timezone.is_naive(value):
            value = timezone.make_aware(value)
        return value.astimezone(dt_timezone.utc)
    return datetime.combine(value, time(23, 59), tzinfo=dt_timezone.utc)


class Mt5Executor:
    def __init__(self, mt5_module=None):
        self.mt5 = mt5_module or _load_mt5()
        self._initialized = False
        self.account = None

    # ------------------------------------------------------------------
    # Connexion et garde-fous
    # ------------------------------------------------------------------
    def connect(self, portfolio: Optional[Portfolio] = None):
        """Ouvre la session MT5 et vérifie que c'est le bon compte."""
        if not self._initialized:
            kwargs = {}
            if settings.MT5_PATH:
                kwargs["path"] = settings.MT5_PATH
            if settings.MT5_LOGIN:
                try:
                    kwargs["login"] = int(settings.MT5_LOGIN)
                except ValueError as error:
                    raise ValueError("MT5_LOGIN doit être le numéro du compte MT5.") from error
                kwargs["password"] = settings.MT5_PASSWORD
                kwargs["server"] = settings.MT5_SERVER
            if not self.mt5.initialize(**kwargs):
                raise RuntimeError(
                    f"Connexion à MetaTrader 5 impossible ({self.mt5.last_error()}). "
                    "Vérifie que le terminal est installé et que MT5_LOGIN, "
                    "MT5_PASSWORD et MT5_SERVER sont corrects dans .env."
                )
            self._initialized = True

        account = self.mt5.account_info()
        if account is None:
            raise RuntimeError(
                f"Aucun compte connecté dans MetaTrader 5 ({self.mt5.last_error()})."
            )
        expected = (portfolio.mt5_login if portfolio else "") or settings.MT5_LOGIN
        if expected and str(account.login) != str(expected).strip():
            raise RuntimeError(
                f"Le terminal MT5 est connecté au compte {account.login}, "
                f"alors que ce portefeuille attend le compte {expected}."
            )
        self.account = account
        return account

    def shutdown(self) -> None:
        if self._initialized:
            self.mt5.shutdown()
            self._initialized = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.shutdown()

    def _ensure_can_trade(self) -> None:
        account = self.account
        if account.trade_mode == ACCOUNT_TRADE_MODE_REAL and not settings.MT5_ALLOW_REAL:
            raise RuntimeError(
                "Compte MT5 réel détecté : l'application ne trade que sur un compte démo. "
                "Pour trader en réel, ajoute MT5_ALLOW_REAL=True dans .env."
            )
        terminal = self.mt5.terminal_info()
        if terminal is None or not terminal.trade_allowed:
            raise RuntimeError(
                "Le trading algorithmique est désactivé dans MetaTrader 5 : "
                "active le bouton « Algo Trading » de la barre d'outils."
            )
        if not account.trade_allowed:
            raise RuntimeError("Ce compte MT5 n'autorise pas le trading.")

    # ------------------------------------------------------------------
    # Symboles
    # ------------------------------------------------------------------
    def symbol_info(self, stock: Stock):
        name = stock.mt5_symbol
        if not self.mt5.symbol_select(name, True):
            raise ValueError(
                f"Symbole « {name} » introuvable dans MT5. Lance "
                "« python manage.py mt5_check --save » pour enregistrer les bons noms."
            )
        info = self.mt5.symbol_info(name)
        if info is None:
            raise ValueError(f"Impossible de lire le symbole « {name} » ({self.mt5.last_error()}).")
        return info

    def conversion_rate(self, info) -> Decimal:
        """Valeur d'une unité de la devise de cotation, en devise du compte.

        Exposition en devise du compte = lots × taille du contrat × prix × ce taux.
        XAUUSD, EURUSD : 1. USDJPY, GBPJPY (cotés en JPY) : 1 / USDJPY.
        """
        quote, account = info.currency_profit, self.account.currency
        if quote == account:
            return Decimal("1")
        # Même suffixe que le symbole (« m » chez Exness : GBPJPYm -> USDJPYm).
        pair = f"{info.currency_base}{quote}"
        suffix = info.name[len(pair):] if info.name.upper().startswith(pair) else ""
        for symbol, inverse in ((f"{quote}{account}{suffix}", False), (f"{account}{quote}{suffix}", True)):
            if not self.mt5.symbol_select(symbol, True):
                continue
            tick = self.mt5.symbol_info_tick(symbol)
            if tick is None or not tick.bid or not tick.ask:
                continue
            mid = (_dec(tick.bid) + _dec(tick.ask)) / 2
            return Decimal("1") / mid if inverse else mid
        raise ValueError(
            f"{info.name} est coté en {quote} : impossible de trouver le cours "
            f"{account}{quote} pour convertir l'exposition en {account}."
        )

    def _mid_price(self, info) -> Decimal:
        tick = self.mt5.symbol_info_tick(info.name)
        if tick is None or not tick.bid or not tick.ask:
            raise RuntimeError(f"Aucune cotation disponible pour {info.name}.")
        return (_dec(tick.bid) + _dec(tick.ask)) / 2

    @staticmethod
    def _round_volume(info, volume: Decimal) -> Decimal:
        """Arrondit un volume (en lots) au pas du symbole, vers le bas."""
        step = _dec(info.volume_step)
        lots = (abs(volume) / step).to_integral_value(rounding=ROUND_DOWN) * step
        lots = min(lots, _dec(info.volume_max))
        return lots if lots >= _dec(info.volume_min) else Decimal("0")

    def lots_for_exposure(self, info, exposure: Decimal, price: Decimal, rate: Decimal = Decimal("1")) -> Decimal:
        """Exposition signée en devise du compte -> volume signé en lots."""
        contract = _dec(info.trade_contract_size)
        if not price or not contract or not rate:
            return Decimal("0")
        lots = self._round_volume(info, _dec(exposure) / (contract * price * rate))
        return lots if exposure >= 0 else -lots

    @staticmethod
    def _filling_mode(mt5, info) -> int:
        if info.filling_mode & SYMBOL_FILLING_FOK:
            return mt5.ORDER_FILLING_FOK
        if info.filling_mode & SYMBOL_FILLING_IOC:
            return mt5.ORDER_FILLING_IOC
        return mt5.ORDER_FILLING_RETURN

    # ------------------------------------------------------------------
    # Cours historiques
    # ------------------------------------------------------------------
    def import_daily_prices(self, stock: Stock, until=None, days_back: int = 420) -> int:
        """Enregistre les bougies journalières MT5 dans PriceData (sans doublons)."""
        info = self.symbol_info(stock)
        end = _as_utc_datetime(until or timezone.now())
        start = end - timedelta(days=days_back)
        rates = self.mt5.copy_rates_range(info.name, self.mt5.TIMEFRAME_D1, start, end)
        if rates is None:
            raise RuntimeError(
                f"Historique indisponible pour {info.name} ({self.mt5.last_error()})."
            )
        rows = [
            PriceData(
                stock=stock,
                date=datetime.fromtimestamp(int(rate["time"]), tz=dt_timezone.utc).date(),
                open_price=_dec(round(float(rate["open"]), 4)),
                high=_dec(round(float(rate["high"]), 4)),
                low=_dec(round(float(rate["low"]), 4)),
                close=_dec(round(float(rate["close"]), 4)),
                volume=int(rate["tick_volume"]),
            )
            for rate in rates
        ]
        before = stock.price_data.count()
        PriceData.objects.bulk_create(rows, ignore_conflicts=True)
        return stock.price_data.count() - before

    # ------------------------------------------------------------------
    # Synchronisation du compte
    # ------------------------------------------------------------------
    def sync_portfolio_positions(self, portfolio: Portfolio) -> List[Position]:
        """Recopie les positions MT5 et l'équité du compte dans le portefeuille.

        Le compte MT5 doit être dédié au portefeuille : toutes ses positions
        sont reprises, regroupées par symbole (volume net).
        """
        account = self.connect(portfolio)
        known = {stock.mt5_symbol: stock for stock in portfolio.instruments.all()}
        known.update(
            {stock.mt5_symbol: stock for stock in Stock.objects.exclude(asset_class=Stock.EQUITY)}
        )

        grouped = {}
        for item in self.mt5.positions_get() or ():
            grouped.setdefault(item.symbol, []).append(item)

        synced = []
        exposure = Decimal("0")
        with transaction.atomic():
            for symbol, items in grouped.items():
                stock = known.get(symbol)
                if stock is None:
                    logger.warning("Position MT5 sur %s ignorée : symbole non suivi.", symbol)
                    continue
                info = self.mt5.symbol_info(symbol)
                contract = _dec(info.trade_contract_size) if info else Decimal("1")
                rate = self.conversion_rate(info) if info else Decimal("1")
                net_lots = sum(
                    (_dec(p.volume) if p.type == POSITION_TYPE_BUY else -_dec(p.volume) for p in items),
                    Decimal("0"),
                )
                same_side = [
                    p for p in items if (p.type == POSITION_TYPE_BUY) == (net_lots >= 0)
                ] or items
                side_volume = sum((_dec(p.volume) for p in same_side), Decimal("0"))
                average = (
                    sum((_dec(p.volume) * _dec(p.price_open) for p in same_side), Decimal("0"))
                    / side_volume
                    if side_volume
                    else Decimal("0")
                )
                price = _dec(items[0].price_current)
                quantity = net_lots * contract
                pnl = sum((_dec(p.profit) + _dec(getattr(p, "swap", 0)) for p in items), Decimal("0"))
                cost = abs(quantity * average * rate)

                position, _ = Position.objects.get_or_create(portfolio=portfolio, stock=stock)
                position.quantity = quantity.quantize(Decimal("0.000001"))
                position.average_cost = average.quantize(Decimal("0.0001"))
                position.current_price = price.quantize(Decimal("0.0001"))
                # Valeur en devise du compte (prix et prix moyen restent dans la devise de cotation).
                position.current_value = (quantity * price * rate).quantize(Decimal("0.0001"))
                position.unrealized_pnl = pnl.quantize(Decimal("0.01"))
                position.unrealized_pnl_percent = (
                    (pnl / cost * 100).quantize(Decimal("0.0001")) if cost else Decimal("0")
                )
                position.save()
                synced.append(position)
                exposure += abs(position.current_value)

            portfolio.positions.exclude(pk__in=[p.pk for p in synced]).update(
                quantity=0, current_value=0, unrealized_pnl=0, unrealized_pnl_percent=0
            )
            equity = _dec(account.equity).quantize(Decimal("0.01"))
            portfolio.total_value = equity
            # Sans levier, équité − exposition = part restée en liquidités.
            portfolio.current_cash = (equity - exposure).quantize(Decimal("0.01"))
            portfolio.save(update_fields=["total_value", "current_cash", "update_at"])
        return synced

    def refresh_open_trades(self, portfolio: Portfolio) -> int:
        """Les ordres au marché MT5 sont exécutés immédiatement : rien à suivre."""
        return 0

    # ------------------------------------------------------------------
    # Ordres
    # ------------------------------------------------------------------
    def execute_signal(self, signal: TradingSignal) -> List[Trade]:
        """Amène la position du symbole à l'exposition cible du signal."""
        if signal.is_executed:
            raise ValueError(f"Le signal {signal.pk} a déjà été exécuté.")
        portfolio = signal.portfolio
        if portfolio is None:
            raise ValueError("Le signal n'est rattaché à aucun portefeuille.")
        if signal.target_value is None:
            raise ValueError(f"Le signal {signal.stock.ticker} n'a pas d'exposition cible.")

        self.connect(portfolio)
        self._ensure_can_trade()
        info = self.symbol_info(signal.stock)
        rate = self.conversion_rate(info)

        price = self._mid_price(info)
        target = self.lots_for_exposure(info, _dec(signal.target_value), price, rate)
        if signal.target_value and not target:
            smallest = _dec(info.volume_min) * _dec(info.trade_contract_size) * price * rate
            raise ValueError(
                f"{signal.stock.ticker} : l'exposition visée ({_fr(abs(_dec(signal.target_value)))} "
                f"{self.account.currency}) est inférieure au plus petit ordre possible "
                f"({info.volume_min:g} lot ≈ {_fr(smallest)} {self.account.currency}). "
                "Augmente le capital du compte ou réduis le nombre d'instruments."
            )
        open_positions = list(self.mt5.positions_get(symbol=info.name) or ())
        current = sum(
            (_dec(p.volume) if p.type == POSITION_TYPE_BUY else -_dec(p.volume) for p in open_positions),
            Decimal("0"),
        )
        delta = target - current
        trades: List[Trade] = []

        # 1. Réduire ou fermer les positions dans le sens opposé à l'ajustement.
        closing_buys = delta < 0
        closable = sorted(
            (p for p in open_positions if (p.type == POSITION_TYPE_BUY) == closing_buys),
            key=lambda p: p.volume,
            reverse=True,
        )
        for item in closable:
            volume = self._round_volume(info, min(_dec(item.volume), abs(delta)))
            if not volume:
                break
            side = "SELL" if item.type == POSITION_TYPE_BUY else "BUY"
            trades.append(self._send(signal, info, side, volume, position_ticket=item.ticket, rate=rate))
            delta += volume if closing_buys else -volume

        # 2. Ouvrir le reste dans le sens de la cible.
        volume = self._round_volume(info, delta)
        if volume:
            trades.append(self._send(signal, info, "BUY" if delta > 0 else "SELL", volume, rate=rate))

        signal.is_executed = True
        signal.executed_at = timezone.now()
        signal.save(update_fields=["is_executed", "executed_at"])
        return trades

    def _send(self, signal, info, side: str, volume: Decimal, position_ticket=None, rate=Decimal("1")) -> Trade:
        mt5 = self.mt5
        tick = mt5.symbol_info_tick(info.name)
        price = tick.ask if side == "BUY" else tick.bid
        request = {
            "action": mt5.TRADE_ACTION_DEAL,
            "symbol": info.name,
            "volume": float(volume),
            "type": mt5.ORDER_TYPE_BUY if side == "BUY" else mt5.ORDER_TYPE_SELL,
            "price": price,
            "deviation": settings.MT5_DEVIATION,
            "magic": settings.MT5_MAGIC,
            "comment": f"momentum s{signal.pk}"[:31],
            "type_time": mt5.ORDER_TIME_GTC,
            "type_filling": self._filling_mode(mt5, info),
        }
        if position_ticket:
            request["position"] = position_ticket

        contract = _dec(info.trade_contract_size)
        trade = Trade.objects.create(
            portfolio=signal.portfolio,
            stock=signal.stock,
            trade_type=side,
            quantity=volume * contract,
            price=_dec(price).quantize(Decimal("0.0001")),
            order_value=(volume * contract * _dec(price) * rate).quantize(Decimal("0.01")),  # devise du compte
            status="PENDING",
            submitted_at=timezone.now(),
        )

        result = mt5.order_send(request)
        if result is None:
            trade.status = "REJECTED"
            trade.error_message = f"Aucune réponse de MT5 ({mt5.last_error()})."
            trade.save(update_fields=["status", "error_message"])
            raise RuntimeError(f"{signal.stock.ticker} : {trade.error_message}")

        trade.external_order_id = str(getattr(result, "order", "") or "")
        if result.retcode in (RETCODE_DONE, RETCODE_DONE_PARTIAL):
            filled = _dec(result.volume) * contract
            trade.status = "FILLED" if result.retcode == RETCODE_DONE else "PARTIALLY_FILLED"
            trade.filled_quantity = filled
            trade.filled_price = _dec(result.price).quantize(Decimal("0.0001"))
            trade.filled_at = timezone.now()
            trade.save()
            return trade
        if result.retcode == RETCODE_PLACED:
            trade.status = "SUBMITTED"
            trade.save()
            return trade

        reason = RETCODE_MESSAGES.get(result.retcode, getattr(result, "comment", "") or "erreur inconnue")
        trade.status = "REJECTED"
        trade.error_message = f"MT5 {result.retcode} : {reason}"
        trade.save()
        raise RuntimeError(f"{signal.stock.ticker} : ordre refusé par MT5 ({reason}).")


def get_mt5_executor() -> Mt5Executor:
    return Mt5Executor()
