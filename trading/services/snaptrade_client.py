from __future__ import annotations

from datetime import datetime
from decimal import Decimal, InvalidOperation
import logging
import uuid
from typing import List, Optional

from django.conf import settings
from django.utils import timezone
from snaptrade_client import SnapTrade, SnapTradeAuth
from snaptrade_client.exceptions import (
    AnyOfValidationError,
    ClientConfigurationError,
    MissingRequiredParametersError,
    MissingRequiredPropertiesError,
    SchemaValidationError,
)

from portfolio.models import Portfolio, Position
from portfolio.models import Trade
from trading.models import Stock, TradingSignal

logger= logging.getLogger(__name__)

# Erreurs levées par le SDK avant tout appel réseau : l'ordre n'est jamais parti.
LOCAL_VALIDATION_ERRORS = (
    SchemaValidationError,
    AnyOfValidationError,
    ClientConfigurationError,
    MissingRequiredParametersError,
    MissingRequiredPropertiesError,
)
# Espace de noms des UUID client_order_id générés par l'application.
CLIENT_ORDER_NAMESPACE = uuid.UUID("6f1d3c52-8a0e-4b7e-9c1a-2d5e7f9b0a11")


class TradingExecutor:
    def __init__(self):
        self.snaptrade = SnapTrade(
            auth=SnapTradeAuth.commercial_api_key(
                consumer_key=settings.SNAPTRADE_CLIENT_SECRET,
                client_id=settings.SNAPTRADE_CLIENT_ID,
            ),
        )

    def _validate_order_setup(self, portfolio: Portfolio, user_secret: str) -> None:
        if not settings.SNAPTRADE_CLIENT_ID or not settings.SNAPTRADE_CLIENT_SECRET:
            raise ValueError("SnapTrade API credentials are not configured.")
        if not portfolio.snaptrade_user_id or not portfolio.snaptrade_account_id:
            raise ValueError("Connect a SnapTrade account to this portfolio first.")
        if not user_secret:
            raise ValueError("The SnapTrade user secret is missing from this portfolio.")
        
    # ------------------------------------------------------------------
    # Connexion du compte courtier (Alpaca paper) via le portail SnapTrade
    # ------------------------------------------------------------------
    def register_user(self, portfolio: Portfolio) -> None:
        """Crée l'utilisateur SnapTrade du portefeuille s'il n'existe pas encore."""
        if portfolio.snaptrade_user_id and portfolio.snaptrade_user_secret:
            return
        user_id = f"momentum-portfolio-{portfolio.pk}-{uuid.uuid4().hex[:8]}"
        response = self.snaptrade.authentication.register_snap_trade_user(
            user_id=user_id
        )
        portfolio.snaptrade_user_id = response.body["userId"]
        portfolio.snaptrade_user_secret = response.body["userSecret"]
        portfolio.save(update_fields=["snaptrade_user_id", "snaptrade_user_secret"])
        logger.info("Registered SnapTrade user %s", portfolio.snaptrade_user_id)

    def get_connection_url(self, portfolio: Portfolio, redirect_url: str) -> str:
        """Renvoie l'URL du portail SnapTrade où l'utilisateur relie son compte."""
        self.register_user(portfolio)
        login_options = {
            "user_id": portfolio.snaptrade_user_id,
            "user_secret": portfolio.snaptrade_user_secret,
            "custom_redirect": redirect_url,
            "connection_type": "trade",
        }
        broker = getattr(settings, "SNAPTRADE_BROKER", "")
        if broker:
            login_options["broker"] = broker
        response = self.snaptrade.authentication.login_snap_trade_user(**login_options)
        redirect_uri = response.body.get("redirectURI")
        if not redirect_uri:
            raise RuntimeError("SnapTrade did not return a connection portal URL.")
        return redirect_uri

    def link_account(self, portfolio: Portfolio) -> str:
        """Enregistre sur le portefeuille le compte courtier connecté.

        Préfère un compte de paper trading (Alpaca paper) s'il y en a un.
        """
        if not portfolio.snaptrade_user_id or not portfolio.snaptrade_user_secret:
            raise ValueError("Register this portfolio with SnapTrade first.")
        response = self.snaptrade.account_information.list_all_user_accounts(
            user_id=portfolio.snaptrade_user_id,
            user_secret=portfolio.snaptrade_user_secret,
        )
        body = response.body
        accounts = list(body.get("results", []) if isinstance(body, dict) else body)
        if not accounts:
            raise ValueError("No brokerage account is connected yet.")
        account = next(
            (item for item in accounts if item.get("is_paper")), accounts[0]
        )
        portfolio.snaptrade_account_id = str(account["id"])
        portfolio.save(update_fields=["snaptrade_account_id"])
        logger.info(
            "Linked %s account %s to portfolio %s",
            account.get("institution_name", "brokerage"),
            portfolio.snaptrade_account_id,
            portfolio.pk,
        )
        return portfolio.snaptrade_account_id

    # ------------------------------------------------------------------
    # Synchronisation positions / liquidités depuis le courtier
    # ------------------------------------------------------------------
    def sync_portfolio_positions(
        self, portfolio: Portfolio, user_secret: str = None
    ) -> List[Position]:
        user_secret = user_secret or portfolio.snaptrade_user_secret
        self._validate_order_setup(portfolio, user_secret)
        credentials = {
            "user_id": portfolio.snaptrade_user_id,
            "user_secret": user_secret,
            "account_id": portfolio.snaptrade_account_id,
        }

        positions_response = self.snaptrade.account_information.get_all_account_positions(
            **credentials
        )
        synced_positions = []
        held_stock_ids = []
        for pos_data in positions_response.body.get("results", []):
            instrument = pos_data.get("instrument", {})
            if instrument.get("kind") not in {"stock", "etf", "adr"}:
                continue
            symbol = instrument.get("raw_symbol") or instrument.get("symbol", "")
            quantity = _to_decimal(pos_data.get("units"))
            if not symbol or quantity <= 0:
                continue

            stock, _ = Stock.objects.get_or_create(
                ticker=symbol,
                defaults={"name": instrument.get("description") or symbol, "is_active": True},
            )
            position, created = Position.objects.update_or_create(
                portfolio=portfolio,
                stock=stock,
                defaults={
                    "quantity": quantity,
                    "average_cost": _to_decimal(pos_data.get("cost_basis")),
                    "current_price": _to_decimal(pos_data.get("price")),
                },
            )
            position.update_current_value()
            position.save()
            synced_positions.append(position)
            held_stock_ids.append(stock.pk)
            action = "Created" if created else "Updated"
            logger.info(f"{action} position: {symbol} - {quantity} shares")

        # Les positions vendues côté courtier sont remises à zéro localement.
        portfolio.positions.exclude(stock_id__in=held_stock_ids).update(
            quantity=0, current_value=0, unrealized_pnl=0, unrealized_pnl_percent=0
        )

        balance_response = self.snaptrade.account_information.get_user_account_balance(
            **credentials
        )
        balances = list(balance_response.body or [])
        usd_balance = next(
            (
                item for item in balances
                if (item.get("currency") or {}).get("code") == "USD"
            ),
            balances[0] if balances else None,
        )
        if usd_balance is not None:
            portfolio.current_cash = _to_decimal(usd_balance.get("cash"))
            logger.info(f"Updated portfolio cash balance to ${portfolio.current_cash}")

        portfolio.calculate_total_value()
        portfolio.save(update_fields=["current_cash", "total_value", "update_at"])
        return synced_positions

    @staticmethod
    def make_client_order_id(reference: str) -> str:
        """UUID déterministe exigé par SnapTrade pour client_order_id.

        La même référence (ex. « momentum-signal-42-1 ») donne toujours le même
        UUID : si une soumission est relancée, le courtier reconnaît l'ordre au
        lieu d'en passer un second.
        """
        return str(uuid.uuid5(CLIENT_ORDER_NAMESPACE, reference))

    def _submit_order(
        self,
        portfolio: Portfolio,
        stock: Stock,
        user_secret: str,
        reference: str,
        trade_values: dict,
        order_values: dict,
    ) -> Trade:
        """Crée le Trade local puis transmet l'ordre au courtier via SnapTrade."""
        client_order_id = self.make_client_order_id(reference) if reference else None
        if client_order_id:
            previous_trade = Trade.objects.filter(client_order_id=client_order_id).first()
            if previous_trade:
                raise ValueError(
                    f"An order for {stock.ticker} was already attempted "
                    f"(status {previous_trade.status}); check it at the broker before retrying."
                )

        trade = Trade.objects.create(
            portfolio=portfolio,
            stock=stock,
            status="PENDING",
            client_order_id=client_order_id,
            **trade_values,
        )
        action = trade_values["trade_type"]
        try:
            order_response = self.snaptrade.trading.place_force_order(
                user_id=portfolio.snaptrade_user_id,
                user_secret=user_secret,
                account_id=portfolio.snaptrade_account_id,
                action=action,
                order_type="Market",
                time_in_force="Day",
                symbol=stock.ticker,
                client_order_id=client_order_id,
                **order_values,
            )
        except LOCAL_VALIDATION_ERRORS as error:
            # Le SDK a refusé l'ordre avant tout appel réseau : rien n'a été
            # transmis, on supprime la trace pour pouvoir réessayer.
            trade.delete()
            logger.error("Order for %s rejected locally by the SDK: %s", stock.ticker, error)
            raise RuntimeError(
                f"{action} order for {stock.ticker} was not sent (invalid request): {error}"
            ) from error
        except Exception as error:
            # Erreur réseau ou réponse du courtier : l'ordre a pu partir.
            trade.error_message = f"Order submission outcome could not be confirmed: {error}"
            trade.save(update_fields=["error_message"])
            logger.exception("Error executing %s order for %s", action, stock.ticker)
            raise RuntimeError(f"{action} order failed for {stock.ticker}: {error}") from error

        self._record_order_response(trade, order_response)
        return trade

    def execute_buy_orders(
        self,
        portfolio: Portfolio,
        buy_list: List[Stock],
        total_value: Decimal,
        user_secret: Optional[str] = None,
        reference: str = "",
    ) -> List[Trade]:
        if not buy_list:
            return []
        self._validate_order_setup(portfolio, user_secret)

        # Calculate equal weight allocation
        allocation_per_stock = (total_value / len(buy_list)).quantize(Decimal("0.01"))
        executed_trades = []
        for index, stock in enumerate(buy_list):
            trade = self._submit_order(
                portfolio,
                stock,
                user_secret,
                f"{reference}-{index + 1}" if reference else "",
                trade_values={
                    "trade_type": "BUY",
                    "quantity": 0,
                    "price": None,
                    "order_value": allocation_per_stock,
                },
                order_values={"notional_value": float(allocation_per_stock)},
            )
            executed_trades.append(trade)
            logger.info(
                "Submitted buy order: $%s notional value of %s",
                allocation_per_stock,
                stock.ticker,
            )
        return executed_trades

    def execute_sell_orders(
        self,
        portfolio: Portfolio,
        sell_list: List[Stock],
        user_secret: Optional[str] = None,
        reference: str = "",
    ) -> List[Trade]:
        if not sell_list:
            return []
        self._validate_order_setup(portfolio, user_secret)

        current_positions = {
            position.stock.ticker: position
            for position in portfolio.get_current_positions()
        }
        executed_trades = []
        for index, stock in enumerate(sell_list):
            position = current_positions.get(stock.ticker)
            if position is None:
                continue
            trade = self._submit_order(
                portfolio,
                stock,
                user_secret,
                f"{reference}-{index + 1}" if reference else "",
                trade_values={
                    "trade_type": "SELL",
                    "quantity": position.quantity,
                    "price": position.current_price,
                    "order_value": position.current_value,
                },
                order_values={"units": float(position.quantity)},
            )
            executed_trades.append(trade)
            logger.info(
                "Submitted sell order: %s shares of %s", position.quantity, stock.ticker
            )
        return executed_trades

    def execute_signal(self, signal: TradingSignal) -> Trade:
        if signal.is_executed:
            raise ValueError(f"Signal {signal.pk} has already been executed.")
        portfolio = signal.portfolio
        if portfolio is None:
            raise ValueError("The trading signal is not linked to a portfolio.")

        reference = f"momentum-signal-{signal.pk}"
        user_secret = portfolio.snaptrade_user_secret
        if signal.signal_type == "BUY":
            if signal.target_value is None or signal.target_value <= 0:
                raise ValueError(
                    f"Buy signal for {signal.stock.ticker} has no positive target value."
                )
            trades = self.execute_buy_orders(
                portfolio, [signal.stock], signal.target_value, user_secret, reference
            )
        elif signal.signal_type == "SELL":
            trades = self.execute_sell_orders(
                portfolio, [signal.stock], user_secret, reference
            )
        else:
            raise ValueError(f"Unsupported signal type: {signal.signal_type}")

        if not trades:
            raise ValueError(f"No order was created for {signal.stock.ticker}.")

        signal.is_executed = True
        signal.executed_at = timezone.now()
        signal.save(update_fields=["is_executed", "executed_at"])
        return trades[0]

    @staticmethod
    def _record_order_response(trade: Trade, response) -> None:
        order = getattr(response, "body", response)
        if isinstance(order, dict):
            order_id = order.get("brokerage_order_id", "")
            order_status = order.get("status", "")
        else:
            order_id = getattr(order, "brokerage_order_id", "")
            order_status = getattr(order, "status", "")

        if order_status in {"FAILED", "REJECTED"}:
            trade.status = "REJECTED"
            trade.error_message = f"SnapTrade returned order status {order_status}."
            trade.save(
                update_fields=["status", "error_message"]
            )
            raise RuntimeError(trade.error_message)
        if not order_id:
            raise RuntimeError("SnapTrade accepted no identifiable brokerage order.")

        trade.external_order_id = order_id
        trade.status = "SUBMITTED"
        trade.submitted_at = timezone.now()
        trade.save(
            update_fields=["external_order_id", "status", "submitted_at"]
        )
            
    # Correspondance statut SnapTrade -> statut Trade
    ORDER_STATUS_MAP = {
        "EXECUTED": "FILLED",
        "PARTIAL": "PARTIALLY_FILLED",
        "CANCELED": "CANCELLED",
        "PARTIAL_CANCELED": "CANCELLED",
        "EXPIRED": "CANCELLED",
        "REJECTED": "REJECTED",
        "FAILED": "REJECTED",
    }

    def update_trade_status(self, trade: Trade, user_secret: str = None) -> bool:
        if not trade.external_order_id or trade.status in [
            "FILLED",
            "CANCELLED",
            "REJECTED",
        ]:
            return False

        portfolio = trade.portfolio
        user_secret = user_secret or portfolio.snaptrade_user_secret
        if not user_secret:
            raise ValueError(
                "SnapTrade user secret is required for trade status updates"
            )

        account_api = self.snaptrade.account_information
        # Le nom de la méthode dépend de la version du SDK SnapTrade :
        # get_account_order (>= 13.4) ou get_user_account_order_detail (versions antérieures).
        get_order = getattr(account_api, "get_account_order", None) or getattr(
            account_api, "get_user_account_order_detail"
        )
        try:
            response = get_order(
                account_id=portfolio.snaptrade_account_id,
                brokerage_order_id=trade.external_order_id,
                user_id=portfolio.snaptrade_user_id,
                user_secret=user_secret,
            )
        except Exception as error:
            logger.error(f"Error updating status for trade {trade.id}: {error}")
            return False

        order = response.body
        old_status = trade.status
        broker_status = str(order.get("status") or "")
        trade.status = self.ORDER_STATUS_MAP.get(broker_status, old_status)

        if order.get("filled_quantity"):
            trade.filled_quantity = _to_decimal(order["filled_quantity"])
        if order.get("execution_price"):
            trade.filled_price = _to_decimal(order["execution_price"])

        if trade.status == "FILLED" and old_status != "FILLED":
            trade.filled_at = timezone.now()
            trade.update_position()

        trade.save()
        if old_status != trade.status:
            logger.info(
                f"Trade {trade.id} status updated: {old_status} -> {trade.status}"
            )
        return True

    def refresh_open_trades(self, portfolio: Portfolio) -> int:
        """Met à jour tous les ordres encore ouverts du portefeuille."""
        open_trades = portfolio.trades.filter(
            status__in=["SUBMITTED", "PARTIALLY_FILLED"]
        ).exclude(external_order_id="")
        return sum(self.update_trade_status(trade) for trade in open_trades)

    def _get_current_stock_price(self, ticker: str) -> Optional[Decimal]:
        # Simplified implementation - in production, use real-time price feed
        
        try:
            from trading.services.massive_client import get_massive_client
            
            massive_client = get_massive_client()
            price = massive_client.get_price_on_date(ticker, datetime.now())
            return Decimal(str(price)) if price else None
        except (ValueError, TypeError) as e:
            logger.error(f"Error gettinf current price for {ticker}: {str(e)}")
            return None
    
    def get_available_cash_for_trading(
        self, portfolio: Portfolio
    ) -> Decimal:
        # Réserve de liquidités définie par CASH_RESERVE_RATIO (5 % par défaut)
        return portfolio.available_cash_for_trading()
    
def get_trading_executor() -> TradingExecutor:
    return TradingExecutor()


def _to_decimal(value) -> Decimal:
    if value in (None, ""):
        return Decimal("0")
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return Decimal("0")
