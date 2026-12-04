from __future__ import annotations

from django.conf import settings
from django.db.models import Q
from django.utils import timezone
from datetime import datetime, timedelta
from typing import Dict, List, Tuple
import logging
from decimal import ROUND_DOWN, Decimal
from trading.models import MomentumScore, Stock, TradingSignal, RebalanceEvent
from portfolio.models import Portfolio

logger= logging.getLogger(__name__)

class MomentumTradingStrategy:
    def __init__(self, portfolio: Portfolio):
        self.portfolio= portfolio
        from trading.services.brokers import get_executor
        from trading.services.momentum_calculator import get_momentum_calculator

        self.momentum_calculator= get_momentum_calculator()
        self.trading_executor= get_executor(portfolio)
        self.rebalance_frequency= getattr(settings, "REBALANCE_FREQUENCY", "weekly")

    @classmethod
    def generate_signals_from_scores(
        cls, portfolio: Portfolio, calculation_date=None
    ) -> Tuple[List[TradingSignal], List[TradingSignal]]:
        """Create recommendations from momentum scores already in the database."""
        if calculation_date is None:
            calculation_date = timezone.now().date()

        scores = list(
            MomentumScore.objects.filter(
                calculation_date=calculation_date, stock__asset_class=Stock.EQUITY
            ).select_related("stock").order_by("-momentum_score", "stock__ticker")
        )
        if not scores:
            raise ValueError("Aucun score momentum disponible pour cette date.")

        existing_signals = list(
            TradingSignal.objects.filter(
                portfolio=portfolio, signal_date=calculation_date
            ).select_related("stock", "momemtum_score")
        )
        if existing_signals:
            return (
                [signal for signal in existing_signals if signal.signal_type == "BUY"],
                [signal for signal in existing_signals if signal.signal_type == "SELL"],
            )

        total_scores = len(scores)
        for index, score in enumerate(scores):
            score.rank = index + 1
            score.quintile = min(5, (index * 5 // total_scores) + 1)
            score.is_top_quintile = score.quintile == 1
            score.save(update_fields=["rank", "quintile", "is_top_quintile"])

        positions = {
            position.stock_id: position
            for position in portfolio.positions.filter(
                quantity__gt=0
            ).select_related("stock")
        }
        buy_scores = [
            score for score in scores
            if score.quintile == 1 and score.stock_id not in positions
        ]
        sell_scores = [
            score for score in scores
            if score.quintile == 5 and score.stock_id in positions
        ]
        # On garde une réserve de liquidités (CASH_RESERVE_RATIO, 5 % par défaut).
        cash = portfolio.available_cash_for_trading()
        allocation = (
            (cash / len(buy_scores)).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
            if buy_scores
            else Decimal("0")
        )

        buy_signals = [
            TradingSignal.objects.create(
                stock=score.stock,
                portfolio=portfolio,
                signal_date=calculation_date,
                signal_type="BUY",
                momemtum_score=score,
                target_value=allocation,
                reason=f"Titre dans le quintile supérieur (rang {score.rank}).",
            )
            for score in buy_scores
        ]
        sell_signals = [
            TradingSignal.objects.create(
                stock=score.stock,
                portfolio=portfolio,
                signal_date=calculation_date,
                signal_type="SELL",
                momemtum_score=score,
                target_quantity=positions[score.stock_id].quantity,
                target_value=positions[score.stock_id].current_value,
                reason=f"Position dans le quintile inférieur (rang {score.rank}).",
            )
            for score in sell_scores
        ]
        return buy_signals, sell_signals
    @classmethod
    def generate_time_series_signals(
        cls, portfolio: Portfolio, scores: Dict[int, MomentumScore], calculation_date
    ) -> List[TradingSignal]:
        """Momentum absolu : chaque instrument suit sa propre tendance sur 12 mois.

        Chaque instrument reçoit la même exposition (position_size_percent de
        la valeur du portefeuille, ou à défaut une part égale de l'équité
        investissable après la réserve) : achat si la tendance est positive,
        vente à découvert si elle est négative et que le portefeuille l'autorise,
        sinon retour en liquidités. La cible est une exposition signée.
        """
        existing = list(
            TradingSignal.objects.filter(
                portfolio=portfolio, signal_date=calculation_date
            ).select_related("stock", "momemtum_score")
        )
        if existing:
            return existing

        instruments = list(portfolio.instruments.all())
        if not instruments:
            raise ValueError("Ce portefeuille n'a aucun instrument à suivre.")
        budget = portfolio.position_budget(len(instruments))
        held = set(
            portfolio.positions.exclude(quantity=0).values_list("stock_id", flat=True)
        )

        signals = []
        for stock in instruments:
            score = scores.get(stock.pk)
            if score is None:
                logger.warning("Pas de score momentum pour %s : instrument ignoré.", stock)
                continue
            trend = score.momentum_score
            percent = f"{trend * 100:+.1f} %".replace(".", ",")
            if trend > 0:
                signal_type, target = "BUY", budget
                reason = f"Tendance 12 mois positive ({percent}) : position acheteuse."
            elif trend < 0 and portfolio.allow_short:
                signal_type, target = "SELL", -budget
                reason = f"Tendance 12 mois négative ({percent}) : position vendeuse."
            else:
                signal_type = "SELL" if stock.pk in held else "HOLD"
                target = Decimal("0")
                reason = f"Tendance 12 mois négative ({percent}) : rester en liquidités."
            signals.append(
                TradingSignal.objects.create(
                    stock=stock,
                    portfolio=portfolio,
                    signal_date=calculation_date,
                    signal_type=signal_type,
                    momemtum_score=score,
                    target_value=target,
                    reason=reason,
                )
            )
        return signals

    def calculate_time_series_scores(self, instruments, calculation_date) -> Dict[int, MomentumScore]:
        """Score 12 mois en sautant le dernier mois, à partir des cours en base."""
        period_start = calculation_date - timedelta(days=365)
        period_end = calculation_date - timedelta(days=30)
        scores = {}
        for stock in instruments:
            price_12m = self.momentum_calculator._get_price_from_db(stock, period_start)
            price_1m = self.momentum_calculator._get_price_from_db(stock, period_end)
            if not price_12m or not price_1m or price_12m <= 0:
                logger.warning("Historique insuffisant pour %s.", stock)
                continue
            score, _ = MomentumScore.objects.update_or_create(
                stock=stock,
                calculation_date=calculation_date,
                defaults={
                    "momentum_score": ((price_1m - price_12m) / price_12m).quantize(
                        Decimal("0.000001")
                    ),
                    "period_start": period_start,
                    "period_end": period_end,
                    "rank": None,
                    "quintile": None,
                    "is_top_quintile": False,
                },
            )
            scores[stock.pk] = score
        return scores

    def should_rebalance(self) -> bool:
        events = RebalanceEvent.objects.filter(execution_status= "COMPLETED")
        if self.portfolio.is_time_series:
            events = events.filter(portfolio=self.portfolio)
        else:
            # Les rééquilibrages antérieurs au suivi par portefeuille concernaient les actions.
            events = events.filter(Q(portfolio=self.portfolio) | Q(portfolio__isnull=True))
        last_rebalance= events.order_by("-date").first()
        
        if not last_rebalance:
            return True
        
        days_since_rebalance= (timezone.now().date() - last_rebalance.date).days
        
        if self.rebalance_frequency == "weekly":
            return days_since_rebalance >= 7
        elif self.rebalance_frequency == "monthly":
            return days_since_rebalance >= 30
        else:
            return False
        
    def execute_rebalance(self, calculation_date: datetime = None) -> RebalanceEvent:
        if calculation_date is None:
            calculation_date= timezone.now().date()
            
        logger.info(f"Starting rebalance for {calculation_date}")
        
        #Create rebalance event
        rebalance_event= RebalanceEvent.objects.create(
            portfolio= self.portfolio,
            date= calculation_date,
            total_stocks_analyzed= 0,
            buy_signals_generated= 0,
            sell_signals_generated= 0,
            execution_status= "IN_PROGRESS",
        )
        
        try:
            if self.portfolio.is_time_series:
                self._run_time_series_steps(rebalance_event, calculation_date)
            else:
                self._run_rebalance_steps(rebalance_event, calculation_date)
        except Exception as error:
            if rebalance_event.execution_status != "FAILED":
                rebalance_event.execution_status = "FAILED"
                rebalance_event.error_message = str(error)
                rebalance_event.save(update_fields=["execution_status", "error_message"])
            logger.exception("Rebalance failed for %s", calculation_date)
            raise

        logger.info(f"Rebalance completed successfully for {calculation_date}")

        return rebalance_event

    def _run_rebalance_steps(self, rebalance_event: RebalanceEvent, calculation_date) -> None:
        #Step 1: Update stock universe and calculate momentum scores
        stocks= self.momentum_calculator.update_stock_universe()
        momentum_scores= self.momentum_calculator.calculate_momentum_scores_bulk(
            stocks, calculation_date
        )
        
        rebalance_event.total_stocks_analyzed= len(momentum_scores)
        
        #Step 2: Rank stocks and determine quintiles
        ranked_scores= self.momentum_calculator.rank_stocks_by_momentum(
            calculation_date
        )
        
        #Step 3: Generate trading signal
        buy_signals, sell_signals= self.generate_trading_signals(calculation_date)
        
        rebalance_event.buy_signals_generated= len(buy_signals)
        rebalance_event.sell_signals_generated= len(sell_signals)
        rebalance_event.save()
        
        #Step 4: Execute trades
        self.execute_trading_signal(buy_signals, sell_signals, rebalance_event)
        
        #Step 5: Update portofolio value:
        self.portfolio.calculate_total_value()
        self.portfolio.save()
        
        rebalance_event.total_portfolio_value = self.portfolio.total_value
        rebalance_event.execution_status= "COMPLETED"
        rebalance_event.completed_at= timezone.now()
        rebalance_event.save()
    
    def _run_time_series_steps(self, rebalance_event: RebalanceEvent, calculation_date) -> None:
        instruments = list(self.portfolio.instruments.all())
        if not instruments:
            raise ValueError("Ce portefeuille n'a aucun instrument à suivre.")
        executor = self.trading_executor

        #Step 1: Prices from the broker (MT5) when it can provide them
        if hasattr(executor, "import_daily_prices"):
            executor.connect(self.portfolio)
            for stock in instruments:
                executor.import_daily_prices(stock, until=calculation_date)

        #Step 2: Trend of each instrument
        scores = self.calculate_time_series_scores(instruments, calculation_date)
        rebalance_event.total_stocks_analyzed = len(scores)
        if not scores:
            raise ValueError("Aucun score momentum : historique de prix insuffisant.")

        #Step 3: Current equity, then target exposures
        executor.sync_portfolio_positions(self.portfolio)
        signals = self.generate_time_series_signals(self.portfolio, scores, calculation_date)
        buy_signals = [signal for signal in signals if signal.signal_type == "BUY"]
        sell_signals = [signal for signal in signals if signal.signal_type == "SELL"]
        rebalance_event.buy_signals_generated = len(buy_signals)
        rebalance_event.sell_signals_generated = len(sell_signals)
        rebalance_event.save()

        #Step 4: Orders, then account state after execution
        self.execute_trading_signal(buy_signals, sell_signals, rebalance_event)
        executor.sync_portfolio_positions(self.portfolio)
        self.portfolio.refresh_from_db()

        rebalance_event.total_portfolio_value = self.portfolio.total_value
        rebalance_event.execution_status = "COMPLETED"
        rebalance_event.completed_at = timezone.now()
        rebalance_event.save()

    def generate_trading_signals(
        self, calculation_date: datetime = None
    ) -> Tuple[List[TradingSignal], List[TradingSignal]]:
        return self.generate_signals_from_scores(self.portfolio, calculation_date)
    
            
    def execute_trading_signal(
        self,
        buy_signals: List[TradingSignal],
        sell_signals: List[TradingSignal],
        rebalance_event: RebalanceEvent
    ):
        executed_trades = []
        errors = []
        for signal in [*sell_signals, *buy_signals]:
            if signal.is_executed:
                continue
            try:
                executed_trades.append(self.trading_executor.execute_signal(signal))
            except (ValueError, RuntimeError) as error:
                errors.append(str(error))

        logger.info("Submitted %s trading orders", len(executed_trades))
        if errors:
            rebalance_event.error_message = "\n".join(errors)
            rebalance_event.execution_status = "FAILED"
            rebalance_event.save(update_fields=["error_message", "execution_status"])
            raise RuntimeError("Ordre(s) non transmis : " + " ; ".join(errors))
        
    def get_strategy_performance(self, days_back: int = 30) -> Dict:
        start_date= timezone.now().date() - timedelta (days=days_back)
        
        # Get recent rebalance events
        recent_rebalances= RebalanceEvent.objects.filter(
            date__gte= start_date, execution_status= "COMPLETED"
        ).order_by("-date")

        # Get recent trading signals
        recent_signals= TradingSignal.objects.filter(
            signal_date__gte= start_date, is_executed= True
        )
        
        # Get portfolio performance
        performance_metrics= self.portfolio.performance_metrics.filter(
            date__gte= start_date
        ).order_by("-date")
        
        buy_signals_count= recent_signals.filter(signal_type="BUY").count()
        sell_signals_count= recent_signals.filter(signal_type="SELL").count()
        
        # Calculate returns if we have performance data
        returns_data= None
        if performance_metrics.count() >=2:
            latest= performance_metrics.first()
            earliest= performance_metrics.last()
            
            if earliest.total_value > 0:
                period_return =(
                    (latest.total_value - earliest.total_value) / earliest.total_value
                ) * 100
                
                returns_data={
                    "period_return_percent": float(period_return),
                    "start_value": float(earliest.total_value),
                    "end_value": float(latest.total_value),
                    "start_date": earliest.date,
                    "end_date": latest.date,
                }
        
        return {
            "rebalance_events": recent_rebalances.count(),
            "buy_signals": buy_signals_count,
            "sell_signals": sell_signals_count,
            "current_portfolio_value": float(self.portfolio.total_value),
            "current_cash": float(self.portfolio.current_cash),
            "active_positions": self.portfolio.positions.filter(quantity__gt= 0).count(),
            "returns": returns_data
        }
        
    def validate_strategy_setup(self) -> Dict:
        validation_result = {"is_valid": True, "issues": [], "warnings": []}

        if self.portfolio.uses_mt5:
            if not self.portfolio.is_time_series:
                validation_result["issues"].append(
                    "Un portefeuille MT5 doit utiliser le momentum absolu."
                )
            if not self.portfolio.instruments.exists():
                validation_result["issues"].append("Aucun instrument à suivre pour ce portefeuille.")
            if not settings.MT5_LOGIN:
                validation_result["warnings"].append(
                    "MT5_LOGIN absent de .env : le terminal utilisera le dernier compte connecté."
                )
            validation_result["is_valid"] = not validation_result["issues"]
            return validation_result

        if self.portfolio.is_time_series:
            validation_result["issues"].append(
                "Le momentum absolu n'est disponible qu'avec un portefeuille MT5 (Exness)."
            )
            validation_result["is_valid"] = False

        # Check portfolio setup
        if not self.portfolio.snaptrade_user_id:
            validation_result["issues"].append("portfolio missing Snaptrade user ID")
            validation_result["is_valid"]= False
        
        if not self.portfolio.snaptrade_account_id:
            validation_result["issues"].append("portfolio missing Snaptrade account ID")
            validation_result["is_valid"]= False
            
        # Check API keys
        if not settings.MASSIVE_API_KEY:
            validation_result["issues"].append("Massive API key not configured")
            validation_result["is_valid"]= False
        
        if not settings.SNAPTRADE_CLIENT_ID or not settings.SNAPTRADE_CLIENT_SECRET:
            validation_result["issues"].append("SnapTrade API credentials not configured")
            validation_result["is_valid"]= False
            
        # Check data availability
        active_stock= Stock.objects.filter(is_active= True).count()
        if active_stock == 0:
            validation_result["warnings"].append("No active stocks in database")
            
        # Check recent momentum calculations
        recent_scores= self.momentum_calculator.get_momentum_statistics()
        if not recent_scores:
            validation_result["warnings"].append("No recent momentum scores calculator")
        return validation_result

    def run_backtest(
        self,
        start_date: datetime,
        end_date: datetime,
        initial_capital: Decimal= Decimal("100000"),
    ) -> Dict:
        # Simplified backtest implementation
        # In production, this would be much more comprehensive
        
        logger.info(f"Running backtest from {start_date} to {end_date}")
        
        results= {
            "start_date": start_date,
            "end_date": end_date,
            "initial_capital": float(initial_capital),
            "final_value": 0,
            "total_return": 0,
            "trades_executed": 0,
            "error": None,
        }
        
        # This is a placeholder for backtest logic
        # In a real implementation, you would:
        # 1. Simulate portfolio starting with initial_capital
        # 2. Step through each rebalance date
        # 3. Calculate momentum scores for each date
        # 4. Execute trades based on signals
        # 5. Track performance over time
        
        results["error"] = "Backtest implementation pending"
        
        return results
    


def get_strategy_engine(portfolio: Portfolio) -> MomentumTradingStrategy:
    return MomentumTradingStrategy(portfolio)
        
        