from django.db import models
from django.utils import timezone

class Stock(models.Model):
    EQUITY = "EQUITY"
    ASSET_CLASSES = [
        (EQUITY, "Action"),
        ("FOREX", "Devise"),
        ("METAL", "Métal précieux"),
    ]

    ticker= models.CharField(max_length=10, unique=True, db_index=True)
    name= models.CharField(max_length=255, blank=True)
    # Seules les actions entrent dans le classement relatif (quintiles) du S&P 500.
    asset_class= models.CharField(max_length=10, choices=ASSET_CLASSES, default=EQUITY, db_index=True)
    # Nom exact du symbole chez le courtier MT5 (ex. « XAUUSDm » sur certains comptes Exness).
    broker_symbol= models.CharField(max_length=32, blank=True)
    # Unité d'une quantité : « actions », « onces », « GBP »…
    unit_label= models.CharField(max_length=20, default="actions")
    sector=models.CharField(max_length=100, blank=True)
    market_cap= models.BigIntegerField(null=True, blank=True)
    is_active=models.BooleanField(default=True)
    creataed_at= models.DateTimeField(auto_now_add=True)
    update_at=models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["ticker"]

    def __str__(self):
        return self.ticker

    @property
    def mt5_symbol(self) -> str:
        return self.broker_symbol or self.ticker

    @property
    def quote_currency(self) -> str:
        """Devise de cotation : « JPY » pour USDJPY ou GBPJPY, « USD » pour une action."""
        if self.asset_class != self.EQUITY and len(self.ticker) >= 6 and self.ticker[:6].isalpha():
            return self.ticker[3:6].upper()
        return "USD"


class PriceData(models.Model):
    stock=models.ForeignKey(
        Stock, on_delete=models.CASCADE, related_name="price_data"
    )
    date= models.DateField(db_index=True)
    open_price= models.DecimalField(max_digits=12, decimal_places=4)
    high= models.DecimalField(max_digits=12, decimal_places=4)
    low= models.DecimalField(max_digits=12, decimal_places=4)
    close= models.DecimalField(max_digits=12, decimal_places=4)
    volume= models.BigIntegerField(default=0)
    ajusted_close= models.DecimalField(max_digits=12, decimal_places=4, null=True, blank=True)
    created_at= models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["stock", "-date"]
        constraints = [
            models.UniqueConstraint(
                fields=["stock", "date"], name="unique_price_per_stock_and_day"
            ),
        ]

    def __str__(self):
        return f"{self.stock} {self.date} : {self.close}"

class MomentumScore(models.Model):
    stock=models.ForeignKey(
            Stock, on_delete=models.CASCADE, related_name="momentum_score"
        )
    calculation_date= models.DateField(db_index=True)
    momentum_score= models.DecimalField(max_digits=10, decimal_places=6)
    rank= models.IntegerField(null=True, blank=True)
    quintile= models.IntegerField(null=True, blank=True)
    is_top_quintile= models.BooleanField(default=False)
    period_start= models.DateField()
    period_end= models.DateField()
    created_at= models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-calculation_date", "rank"]
        constraints = [
            models.UniqueConstraint(
                fields=["stock", "calculation_date"],
                name="unique_score_per_stock_and_date",
            ),
        ]

    def __str__(self):
        return f"{self.stock} {self.calculation_date} : {self.momentum_score}"

    @classmethod
    def calculate_quintiles_for_date(cls, calculation_date= None):
        if calculation_date is None:
             calculation_date= timezone.now().date()
             
        scores= cls.objects.filter(
            calculation_date= calculation_date, stock__asset_class= Stock.EQUITY
        ).order_by("-momentum_score")
        
        if not scores.exists():
            return
        
        total_stocks= scores.count()

        for i, score in enumerate(scores):
            score.rank= i +1
            score.quintile= min(5, (i * 5 // total_stocks) + 1)
            score.is_top_quintile= score.quintile == 1
            score.save(update_fields=["rank", "quintile", "is_top_quintile"])
            
            
class TradingSignal(models.Model):
    SIGNAL_TYPES=[
        ("BUY", "Achat"),
        ("SELL", "Vente"),
        ("HOLD", "Conserver"),
    ]
    stock=models.ForeignKey(
                Stock, on_delete=models.CASCADE, related_name="trading_signals"
            )
    portfolio = models.ForeignKey(
        "portfolio.Portfolio",
        on_delete=models.CASCADE,
        related_name="signals",
        null=True,
        blank=True,
    )
    signal_date= models.DateField(db_index=True)
    signal_type= models.CharField(max_length=4, choices=SIGNAL_TYPES)
    momemtum_score= models.ForeignKey(
        MomentumScore, on_delete= models.CASCADE, null= True
    )
    target_quantity= models.IntegerField(null=True, blank=True)
    target_value= models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    reason= models.TextField(blank=True)
    is_executed= models.BooleanField(default=False)
    executed_at= models.DateTimeField(null=True, blank=True)
    created_at= models.DateTimeField(auto_now_add=True)
    
    class Meta:
        db_table="trading_sigals"
        ordering=["-signal_date", "-created_at"]
        indexes=[
            models.Index(fields=["signal_date", "signal_type"]),
            models.Index(fields=["is_executed"]),
        ]

    def __str__(self):
        return f"{self.signal_type} {self.stock} ({self.signal_date})"

class RebalanceEvent(models.Model):
    portfolio= models.ForeignKey(
        "portfolio.Portfolio",
        on_delete=models.CASCADE,
        related_name="rebalance_events",
        null=True,
        blank=True,
    )
    date= models.DateField(db_index=True)
    total_stocks_analyzed= models.IntegerField()
    buy_signals_generated= models.IntegerField()
    sell_signals_generated= models.IntegerField()
    total_portfolio_value= models.DecimalField(
        max_digits=15, decimal_places=2, null=True, blank=True
    )
    execution_status= models.CharField(
        max_length=20,
        choices=[
            ("PENDING", "En attente"),
            ("IN_PROGRESS", "En cours"),
            ("COMPLETED", "Terminé"),
            ("FAILED", "Échoué"),
        ],
        default="PENDING",
    )
    error_message= models.TextField(blank=True)
    created_at= models.DateTimeField(auto_now_add=True)
    completed_at= models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f"Rééquilibrage {self.date} ({self.execution_status})"


class BacktestRun(models.Model):
    """Résultat d'un backtest : indicateurs, référence et courbe de valeur."""
    portfolio= models.ForeignKey(
        "portfolio.Portfolio", on_delete=models.CASCADE, related_name="backtests"
    )
    start_date= models.DateField()
    end_date= models.DateField()
    parameters= models.JSONField(default=dict)
    metrics= models.JSONField(default=dict)
    benchmark_metrics= models.JSONField(default=dict)
    rebalances= models.IntegerField(default=0)
    trades= models.IntegerField(default=0)
    costs= models.DecimalField(max_digits=15, decimal_places=2, default=0)
    # [[date ISO, valeur stratégie, valeur référence, exposition brute], ...]
    curve= models.JSONField(default=list)
    notes= models.JSONField(default=list)
    created_at= models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"Backtest {self.portfolio} {self.start_date} → {self.end_date}"
