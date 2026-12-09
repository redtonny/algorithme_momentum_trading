from decimal import ROUND_DOWN, Decimal

from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models

# Les achats en montant (notional) chez Alpaca donnent des fractions d'action :
# les quantités doivent donc être décimales, pas entières.
QUANTITY_FIELD = dict(max_digits=18, decimal_places=6)


class Portfolio(models.Model):
    SNAPTRADE = "SNAPTRADE"
    MT5 = "MT5"
    BROKERS = [
        (SNAPTRADE, "Alpaca via SnapTrade"),
        (MT5, "Exness via MetaTrader 5"),
    ]
    CROSS_SECTIONAL = "CROSS_SECTIONAL"
    TIME_SERIES = "TIME_SERIES"
    STRATEGIES = [
        (CROSS_SECTIONAL, "Momentum relatif (classement des actions par quintile)"),
        (TIME_SERIES, "Momentum absolu (tendance propre à chaque instrument)"),
    ]

    name= models.CharField(max_length=100, unique=True)
    description= models.TextField(blank=True)
    initial_cash= models.DecimalField(max_digits=15, decimal_places=2)
    current_cash= models.DecimalField(max_digits=15, decimal_places=2)
    total_value= models.DecimalField(max_digits=15, decimal_places=2)
    snaptrade_user_id= models.CharField(max_length=100, blank=True)
    snaptrade_account_id=  models.CharField(max_length=100, blank=True)
    snaptrade_user_secret= models.CharField(max_length=100, blank=True)
    broker= models.CharField(max_length=10, choices=BROKERS, default=SNAPTRADE)
    strategy= models.CharField(max_length=20, choices=STRATEGIES, default=CROSS_SECTIONAL)
    # Momentum absolu : instruments suivis (ex. XAUUSD, GBPUSD) et autorisation de vendre à découvert.
    instruments= models.ManyToManyField("trading.Stock", blank=True, related_name="portfolios")
    allow_short= models.BooleanField(default=False)
    # Momentum absolu : exposition de chaque position en % de la valeur du portefeuille.
    # Vide = l'équité investissable (après réserve) est répartie à parts égales.
    position_size_percent= models.DecimalField(
        max_digits=5,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("0.01")), MaxValueValidator(Decimal("100"))],
    )
    # Numéro du compte MT5 attendu : on refuse de trader si le terminal est connecté à un autre compte.
    mt5_login= models.CharField(max_length=20, blank=True)
    is_active= models.BooleanField(default=True)
    created_at= models.DateTimeField(auto_now_add=True)
    update_at= models.DateTimeField(auto_now=True)
    
    class Meta:
        db_table="portfolios"
        ordering=["name"]

    def __str__(self):
        return self.name

    @property
    def uses_mt5(self) -> bool:
        return self.broker == self.MT5

    @property
    def is_time_series(self) -> bool:
        return self.strategy == self.TIME_SERIES

    @property
    def is_connected(self) -> bool:
        """Vrai quand un compte courtier est rattaché au portefeuille."""
        if self.uses_mt5:
            return bool(self.mt5_login)
        return bool(
            self.snaptrade_user_id
            and self.snaptrade_user_secret
            and self.snaptrade_account_id
        )

    @staticmethod
    def cash_reserve_ratio() -> Decimal:
        from django.conf import settings

        reserve_ratio = Decimal(str(getattr(settings, "CASH_RESERVE_RATIO", "0.05")))
        return min(max(reserve_ratio, Decimal("0")), Decimal("1"))

    def available_cash_for_trading(self) -> Decimal:
        """Liquidités investissables, après la réserve CASH_RESERVE_RATIO."""
        cash = max(self.current_cash or Decimal("0"), Decimal("0"))
        return (cash * (Decimal("1") - self.cash_reserve_ratio())).quantize(Decimal("0.01"))

    def position_budget(self, instrument_count: int) -> Decimal:
        """Exposition visée pour chaque instrument (momentum absolu).

        Avec position_size_percent, chaque position vaut ce pourcentage de la
        valeur du portefeuille ; le total ne dépasse jamais l'équité
        investissable (la réserve de liquidités est toujours respectée).
        """
        if instrument_count <= 0:
            return Decimal("0")
        equal_share = self.investable_equity() / instrument_count
        if self.position_size_percent:
            equity = max(self.total_value or Decimal("0"), Decimal("0"))
            budget = min(equity * self.position_size_percent / 100, equal_share)
        else:
            budget = equal_share
        return budget.quantize(Decimal("0.01"), rounding=ROUND_DOWN)

    def investable_equity(self) -> Decimal:
        """Valeur totale investissable (momentum absolu), après la même réserve."""
        equity = max(self.total_value or Decimal("0"), Decimal("0"))
        return (equity * (Decimal("1") - self.cash_reserve_ratio())).quantize(Decimal("0.01"))

    def get_current_positions(self):
        # Une quantité négative est une vente à découvert (momentum absolu sur MT5).
        return self.positions.exclude(quantity=0).select_related("stock")

    def calculate_total_value(self) -> Decimal:
        """Liquidités + valeur de marché des positions ouvertes."""
        positions_value = sum(
            (position.current_value for position in self.get_current_positions()),
            Decimal("0"),
        )
        self.total_value = (self.current_cash or Decimal("0")) + positions_value
        return self.total_value


class Position(models.Model):
    portfolio= models.ForeignKey(
        Portfolio, on_delete= models.CASCADE, related_name="positions"
    )
    stock= models.ForeignKey("trading.Stock", on_delete=models.CASCADE)
    quantity= models.DecimalField(default=0, **QUANTITY_FIELD)
    average_cost= models.DecimalField(max_digits=12, decimal_places=4, default=0)
    current_price= models.DecimalField(max_digits=12, decimal_places=4, null=True, blank=True)
    current_value= models.DecimalField(max_digits=15, decimal_places=4, default=0)
    unrealized_pnl= models.DecimalField(max_digits=15, decimal_places=2, default=0)
    unrealized_pnl_percent= models.DecimalField(max_digits=8, decimal_places=4, default=0)
    last_update= models.DateTimeField(auto_now=True)
    created_at= models.DateTimeField(auto_now_add=True)
    
    class Meta:
        db_table="positions"
        unique_together=("portfolio", "stock")
        ordering=["-current_value"]

    def __str__(self):
        return f"{self.portfolio} · {self.stock} × {self.quantity}"

    def update_current_value(self) -> None:
        """Recalcule valeur et P&L latent à partir du dernier prix connu."""
        quantity = Decimal(self.quantity or 0)
        price = self.current_price if self.current_price is not None else self.average_cost
        cost = quantity * Decimal(self.average_cost or 0)
        self.current_value = quantity * Decimal(price or 0)
        self.unrealized_pnl = self.current_value - cost
        self.unrealized_pnl_percent = (
            self.unrealized_pnl / cost * 100 if cost else Decimal("0")
        )

class Trade(models.Model):
    TRADE_TYPES=[
        ("BUY", "Achat"),
        ("SELL", "Vente"),
    ]
    
    STATUS_CHOICES=[
        ("PENDING", "En attente"),
        ("SUBMITTED", "Transmis"),
        ("FILLED", "Exécuté"),
        ("PARTIALLY_FILLED", "Partiellement exécuté"),
        ("CANCELLED", "Annulé"),
        ("REJECTED", "Rejeté"),
    ]
    portfolio= models.ForeignKey(
        Portfolio, on_delete=models.CASCADE, related_name="trades"
    )
    stock= models.ForeignKey("trading.Stock", on_delete=models.CASCADE)
    trade_type= models.CharField(max_length=4, choices=TRADE_TYPES)
    quantity= models.DecimalField(**QUANTITY_FIELD)
    price= models.DecimalField(max_digits=12, decimal_places=4, null=True, blank=True)
    filled_quantity= models.DecimalField(default=0, **QUANTITY_FIELD)
    filled_price= models.DecimalField(
        max_digits=12, decimal_places=4, null=True, blank=True
    )
    order_value= models.DecimalField(
        max_digits=15, decimal_places=2, null=True, blank=True
    )
    status= models.CharField(max_length=20, choices=STATUS_CHOICES, default="PENDING")
    external_order_id= models.CharField(max_length=100, blank=True)
    client_order_id= models.CharField(
        max_length=100, blank=True, null=True, default=None, unique=True
    )
    snaptrade_order_id= models.CharField(max_length=100, blank=True)
    commission= models.DecimalField(max_digits=10, decimal_places=2, default=0)
    error_message= models.TextField(blank=True)
    submitted_at= models.DateTimeField(null=True, blank=True)
    filled_at= models.DateTimeField(null=True, blank=True)
    created_at= models.DateTimeField(auto_now_add=True)
    
    class Meta:
        db_table="trades"
        ordering=["-created_at"]
        indexes=[
            models.Index(fields=["portfolio","status"]),
            models.Index(fields=["status", "created_at"]),
        ]

    def __str__(self):
        return f"{self.trade_type} {self.stock} ({self.status})"

    def update_position(self) -> None:
        """Répercute un ordre exécuté sur la position locale du portefeuille.

        Les liquidités sont ensuite resynchronisées depuis le courtier
        (TradingExecutor.sync_portfolio_positions).
        """
        filled_quantity = Decimal(self.filled_quantity or 0)
        if filled_quantity <= 0:
            return
        fill_price = Decimal(self.filled_price or self.price or 0)
        position, _ = Position.objects.get_or_create(
            portfolio=self.portfolio, stock=self.stock
        )
        old_quantity = Decimal(position.quantity or 0)

        if self.trade_type == "BUY":
            new_quantity = old_quantity + filled_quantity
            if new_quantity > 0:
                position.average_cost = (
                    old_quantity * Decimal(position.average_cost or 0)
                    + filled_quantity * fill_price
                ) / new_quantity
        else:
            new_quantity = max(old_quantity - filled_quantity, Decimal("0"))

        position.quantity = new_quantity
        if fill_price:
            position.current_price = fill_price
        position.update_current_value()
        position.save()


class PerformanceMetric(models.Model):
    portfolio= models.ForeignKey(
        Portfolio, on_delete=models.CASCADE, related_name="performance_metrics"
    )
    date= models.DateField()
    total_value= models.DecimalField(max_digits=15, decimal_places=2)
    cash_value= models.DecimalField(max_digits=15, decimal_places=2)
    position_value= models.DecimalField(max_digits=15, decimal_places=2)
    daily_return= models.DecimalField(
        max_digits=8, decimal_places=6, null=True, blank=True
    )
    cumulative_return= models.DecimalField(
        max_digits=8, decimal_places=6, null=True, blank=True
    )
    total_trades= models.IntegerField(default=0)
    winning_trades= models.IntegerField(default=0)
    losing_trades= models.IntegerField(default=0)
    created_at= models.DateTimeField(auto_now_add=True)
    
    class Meta:
        db_table="performance_metrics"
        unique_together= ("portfolio", "date")
        ordering= ["-date"]
        indexes=[
            models.Index(fields=["portfolio","date"]),
        ]