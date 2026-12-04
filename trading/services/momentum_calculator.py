from __future__ import annotations

from django.conf import settings
from django.utils import timezone
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Dict, List, Optional, Tuple
import pandas as pd
import numpy as np
import logging
import time

from trading.models import Stock, PriceData, MomentumScore
from trading.services.massive_client import get_massive_client

logger = logging.getLogger(__name__)

class MomentumCalculator:
    def __init__(self):
        self.massive_client = get_massive_client()
        self.lookback= getattr(settings, "MOMENTUM_LOOKBACK_MONTHS", 12)
        self.skip_months= getattr (settings, "MOMENTUM_SKIP_MONTHS", 1)
    
    def calculate_momentum_for_stock(
        self, stock: Stock, calculation_date: datetime= None
    ) -> Optional[Decimal]:
        if calculation_date is None:
            calculation_date= timezone.now()
            
        #Get required dates
        twelve_months_ago= calculation_date - timedelta(days=365)
        one_month_ago= calculation_date - timedelta(days=30)
        
        try:
            price_12m= self._get_price_from_db(
                stock, twelve_months_ago, tolerance_days= 7
            )
            price_1m= self._get_price_from_db(
                stock, one_month_ago, tolerance_days= 7
            )
            
            if not price_12m:
                price_12m= self._get_price_from_api(stock.ticker, twelve_months_ago)
            
            if not price_1m:
                price_1m= self._get_price_from_api(stock.ticker, one_month_ago)
            
            if price_12m and price_1m and price_12m > 0:
                momentum= (price_1m - price_12m) / price_12m
                return Decimal(str(momentum))

            logger.warning(
                f"Could not calculate momentum for {stock.ticker}:"
                f"price_12m= {price_12m}, price_1m= {price_1m}"
            )
            return None
        except ValueError:
            logger.error(
                f"Error calculating momentum for {stock.ticker}: Invalid price data"
            )
            return None
    
    def _get_price_from_db(
        self, stock: Stock, target_date: datetime, tolerance_days: int = 7
    ) -> Optional[Decimal]:
        start_date= target_date - timedelta(days= tolerance_days)
        end_date= target_date + timedelta(days= tolerance_days)
        
        price_data = stock.price_data.filter(
            date__gte=start_date, date__lte=end_date
        ).order_by("date")
        target_day = target_date.date() if hasattr(target_date, "date") else target_date
        closest_price = min(
            price_data,
            key=lambda item: abs((item.date - target_day).days),
            default=None,
        )

        return closest_price.close if closest_price else None
    
    def _get_price_from_api(
        self, ticker: str, target_date: datetime
    )-> Optional[Decimal]:
        try:
            price= self.massive_client.get_price_on_date(ticker, target_date)
            return Decimal(str(price)) if price else None
        except (ValueError, TypeError):
            logger.error(
                f"Error fetching price from API for {ticker}: Invalid API response"
            )
            return None

    def calculate_momentum_scores_bulk(
        self, stock_list: List[Stock]= None, calculation_date: datetime= None
    ) -> List[MomentumScore]:
        
        if calculation_date is None:
            calculation_date= timezone.now().date()
        
        if stock_list is None:
            stock_list= Stock.objects.filter(is_active=True)

        stock_list = list(stock_list)
        momentum_scores=[]
        stocks_missing_local_prices = []
        period_start = calculation_date - timedelta(days=365)
        period_end = calculation_date - timedelta(days=30)

        for stock in stock_list:
            price_12m = self._get_price_from_db(stock, period_start)
            price_1m = self._get_price_from_db(stock, period_end)
            if price_12m and price_1m and price_12m > 0:
                score, _ = MomentumScore.objects.update_or_create(
                    stock=stock,
                    calculation_date=calculation_date,
                    defaults={
                        "momentum_score": (price_1m - price_12m) / price_12m,
                        "period_start": period_start,
                        "period_end": period_end,
                    },
                )
                momentum_scores.append(score)
            else:
                stocks_missing_local_prices.append(stock)

        if not stocks_missing_local_prices:
            return momentum_scores

        tickers = [stock.ticker for stock in stocks_missing_local_prices]
        logger.info(
            "Calculating momentum from Massive for %s stocks without local prices",
            len(tickers),
        )

        try:
            bulk_momentum_data= self.massive_client.fetch_bulk_momentum_data(
                tickers= tickers, calculation_date= calculation_date
            )
            logger.info(f"Successfully fetched bulk momentum data for {len(bulk_momentum_data)} stocks")

            stocks_missing_api_prices = []
            for stock in stocks_missing_local_prices:
                try:
                    ticker_data= bulk_momentum_data.get(stock.ticker, {})
                    price_12m= ticker_data.get("price_12m")
                    price_1m= ticker_data.get("price_1m")
                    
                    if price_12m and price_1m and price_12m > 0:
                        momentum= (price_1m - price_12m) / price_12m
                        momentum_decimal= Decimal(str(momentum))
                        
                        momentum_score, created= (
                            MomentumScore.objects.update_or_create(
                                stock=stock,
                                calculation_date= calculation_date,
                                defaults={
                                    "momentum_score": momentum_decimal,
                                    "period_start": period_start,
                                    "period_end": period_end,
                                },
                            )
                        )
                        momentum_scores.append(momentum_score)
                        
                        action= "Created" if created else "Updated"
                        logger.info(f"{action} momentum score for {stock.ticker}: {momentum_decimal:.6f}")
                    else:
                        logger.warning(
                            f"Could not calculate momentum for {stock.ticker}:"
                            f"price_12m= {price_12m}, price_1m= {price_1m}"
                        )
                        stocks_missing_api_prices.append(stock)
                except (ValueError, TypeError) as e:
                    logger.error(f"Error processing momentum for {stock.ticker}: {str(e)}")
                    stocks_missing_api_prices.append(stock)
            logger.info(
                f"Processed {len(momentum_scores)} momentum scores successfully"
            )
            if stocks_missing_api_prices:
                momentum_scores.extend(
                    self._calculate_momentum_score_individual(
                        stocks_missing_api_prices, calculation_date
                    )
                )
        
        except Exception as e:
            logger.error(f"Error in bulk momentum calculation: {str(e)}")
            
            logger.info("Falling back to individual API calls...")
            momentum_scores.extend(
                self._calculate_momentum_score_individual(
                    stocks_missing_local_prices, calculation_date
                )
            )
        
        return momentum_scores
    
    def _calculate_momentum_score_individual(
        self, stock_list: List[Stock], calculation_date: datetime
    ) -> List[MomentumScore]:
        """Fallback methode using individual API calls with enhanced rate limiting"""

        momentum_scores=[]
        
        logger.info(
            f"Using individual API calls for {len(stock_list)} stocks with rate limiting"
        )
        
        for i, stock in enumerate(stock_list):
            try:
                momentum= self.calculate_momentum_for_stock(stock, calculation_date)
                if momentum is not None:
                    momentum_score, created= MomentumScore.objects.update_or_create(
                        stock= stock,
                        calculation_date= calculation_date,
                        defaults={
                            "momentum_score": momentum,
                            "period_start": calculation_date - timedelta(days=365),
                            "period_end": calculation_date - timedelta(days= 30)
                        },
                    )
                    momentum_scores.append(momentum_score)
                    
                    if created:
                        logger.info(f"Created momentum score for {stock.ticker}: {momentum}")
                    else:
                        logger.info(f"Updated momentum score for {stock.ticker}: {momentum}")
                
                if (i + 1) % 5 == 0:
                    logger.info(f"Processed {i + 1}/{len(stock_list)} stocks")
                
                if (i + 1) %3 == 0 and i + 1 < len(stock_list):
                    time.sleep(2)
            except Exception as e:
                logger.error(f"Error processing {stock.ticker}: {str(e)}")
                
        return momentum_scores
    
    def rank_stocks_by_momentum(
        self, calculation_date: datetime = None
    ) -> List[MomentumScore]:
        if calculation_date is None:
            calculation_date= timezone.now().date()
            
        MomentumScore.calculate_quintiles_for_date(calculation_date)
        
        return MomentumScore.objects.filter(
            calculation_date= calculation_date, stock__asset_class= Stock.EQUITY
        ).order_by("-momentum_score")
    
    def get_top_quintile_stocks(self, calculation_date: datetime= None) -> List[Stock]:
        if calculation_date is None:
            calculation_date= timezone.now().date()
        
        momentum_scores=(
            MomentumScore.objects.filter(
                calculation_date= calculation_date, is_top_quintile= True
            ).select_related("stock").order_by("-momentum_score")
        )
        return [score.stock for score in momentum_scores]
    
    def get_bottom_quintile_stocks(
        self, calculation_date: datetime = None
    ) -> List[Stock]:
        if calculation_date is None:
            calculation_date= timezone.now().date()
            
        momentum_scores = (
            MomentumScore.objects.filter(calculation_date= calculation_date, quintile= 5).select_related("stock").order_by("momentum_score")
        )
        
        return [score.stock for score in momentum_scores]
    
    def update_stock_universe(self, tickers: List[str] = None) -> List[Stock]:
        # L'univers par défaut est la liste des grandes capitalisations du S&P 500
        # définie dans momentum_universe (Massive n'expose pas la composition de l'indice).
        from trading.services.momentum_universe import SP500_LARGE_CAPS

        if tickers is None:
            tickers = list(SP500_LARGE_CAPS)

        stocks = []
        for ticker in tickers:
            stock, created = Stock.objects.get_or_create(
                ticker= ticker,
                defaults={"name": SP500_LARGE_CAPS.get(ticker, ticker), "is_active": True},
            )
            stocks.append(stock)

            if created:
                logger.info(f"Added new stock: {ticker}")
        return stocks
    
    def backfill_price_data(self, stock: Stock, days_back: int = 420) -> int:
        end_date= timezone.now().date()
        start_date = end_date - timedelta(days=days_back)
        
        try:
            api_data= self.massive_client.fetch_stock_data(
                ticker= stock.ticker,
                start_date= start_date.strftime("%Y-%m-%d"),
                end_date= end_date.strftime("%Y-%m-%d")
            )
            bar_dates = {
                date.fromisoformat(item["date"]) if isinstance(item["date"], str) else item["date"]
                for item in api_data
            }
            existing_dates = set(
                stock.price_data.filter(date__in=bar_dates).values_list("date", flat=True)
            )

            new_records = []
            for data_point in api_data:
                bar_date = data_point["date"]
                if isinstance(bar_date, str):
                    bar_date = date.fromisoformat(bar_date)
                if bar_date in existing_dates:
                    continue

                close = Decimal(str(data_point["close"]))
                new_records.append(
                    PriceData(
                        stock=stock,
                        date=bar_date,
                        open_price=Decimal(str(data_point["open"])),
                        high=Decimal(str(data_point["high"])),
                        low=Decimal(str(data_point["low"])),
                        close=close,
                        volume=int(data_point.get("volume") or 0),
                        ajusted_close=Decimal(
                            str(data_point.get("adjusted_close") or close)
                        ),
                    )
                )

            if new_records:
                PriceData.objects.bulk_create(new_records, ignore_conflicts=True)
            logger.info(
                "Backfilled %s price records for %s",
                len(new_records),
                stock.ticker,
            )
            return len(new_records)
            
        except (KeyError, ValueError, TypeError) as error:
            logger.error(
                "Error backfilling data for %s: %s", stock.ticker, error
            )
            return 0
        
    def get_momentum_statistics(self, calculation_date: datetime = None) -> Dict:
        if calculation_date is None:
            calculation_date= timezone.now().date()
            
        scores = MomentumScore.objects.filter(calculation_date= calculation_date)
        
        if not scores.exists():
            return {}
        momentum_values= [float(score.momentum_score) for score in scores]
        
        return {
            "total_stocks": len(momentum_values),
            "mean_momentum": np.mean(momentum_values),
            "median_momentum": np.median(momentum_values),
            "std_momentum": np.std(momentum_values),
            "min_momentum": min(momentum_values),
            "max_momentum": max(momentum_values),
            "top_quintile_threshold": np.percentile(momentum_values, 80),
            "bottom_quintile_threshold": np.percentile(momentum_values, 20),
        }
        
    def validate_momentum_calculation(
        self, stock: Stock, calculation_date: datetime= None
    ) -> Dict:
        if calculation_date is None:
            calculation_date= timezone.now().date()
        
        twelve_months_ago= calculation_date - timedelta(days=365)
        one_month_ago= calculation_date - timedelta(days=30)
        
        validation_result = {
            "stock": stock.ticker,
            "calculation_date": calculation_date,
            "has_sufficient_data": False,
            "price_12m": None,
            "price_1m": None,
            "momentum_score": None,
            "data_points_available": 0
        }
        
        data_count = stock.price_data.filter(
            date__gte=twelve_months_ago - timedelta(days=7),
            date__lte=calculation_date,
        ).count()
        
        validation_result["data_points_available"] = data_count
        validation_result["has_sufficient_data"] = data_count >= 240
        
        try:
            validation_result["momentum_score"]=  self.calculate_momentum_for_stock(
                stock, calculation_date
            )
        except (ValueError, TypeError) as e:
            validation_result["error"] = str(e)
        
        return validation_result
    


def get_momentum_calculator() -> MomentumCalculator:
    return MomentumCalculator()
