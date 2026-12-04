from django import forms

from portfolio.models import Portfolio
from trading.models import Stock


class PortfolioForm(forms.ModelForm):
    class Meta:
        model = Portfolio
        fields = (
            "name",
            "description",
            "initial_cash",
            "broker",
            "strategy",
            "instruments",
            "allow_short",
            "position_size_percent",
            "mt5_login",
        )
        labels = {
            "name": "Nom",
            "description": "Description",
            "initial_cash": "Capital de départ ($)",
            "broker": "Courtier",
            "strategy": "Stratégie",
            "instruments": "Instruments suivis",
            "allow_short": "Autoriser la vente à découvert",
            "position_size_percent": "Taille de chaque position (% du capital)",
            "mt5_login": "Numéro du compte MT5",
        }
        help_texts = {
            "description": "Facultatif : l’objectif ou le style de ce portefeuille.",
            "initial_cash": "Sert de référence ; la valeur réelle vient du courtier après synchronisation.",
            "strategy": "Le momentum absolu est réservé aux portefeuilles MT5 (Exness).",
            "instruments": "Momentum absolu uniquement. La liste se remplit avec « python manage.py mt5_check --save ».",
            "allow_short": "Momentum absolu : vendre l’instrument quand sa tendance est négative, au lieu de rester en liquidités.",
            "position_size_percent": "Momentum absolu : ex. 2,5 = chaque position vaut 2,5 % de la valeur du portefeuille. Vide = 95 % répartis à parts égales.",
            "mt5_login": "Garde-fou : aucun ordre n’est passé si le terminal MT5 est connecté à un autre compte.",
        }
        widgets = {
            "name": forms.TextInput(attrs={"placeholder": "Ex. Long terme"}),
            "description": forms.Textarea(attrs={"rows": 3}),
            "initial_cash": forms.NumberInput(attrs={"min": "0.01", "step": "0.01"}),
            "instruments": forms.CheckboxSelectMultiple,
            "mt5_login": forms.TextInput(attrs={"inputmode": "numeric", "autocomplete": "off"}),
            "position_size_percent": forms.NumberInput(attrs={"min": "0.01", "max": "100", "step": "0.01", "placeholder": "Ex. 2,5"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["instruments"].queryset = Stock.objects.exclude(
            asset_class=Stock.EQUITY
        ).filter(is_active=True, broker_symbol__gt="")

    def clean(self):
        cleaned = super().clean()
        broker = cleaned.get("broker")
        strategy = cleaned.get("strategy")
        if broker == Portfolio.MT5:
            if strategy != Portfolio.TIME_SERIES:
                self.add_error("strategy", "Un portefeuille MT5 utilise le momentum absolu.")
            if not cleaned.get("instruments"):
                self.add_error("instruments", "Choisis au moins un instrument.")
            login = (cleaned.get("mt5_login") or "").strip()
            if not login.isdigit():
                self.add_error("mt5_login", "Indique le numéro du compte MT5 (chiffres uniquement).")
            cleaned["mt5_login"] = login
        elif strategy == Portfolio.TIME_SERIES:
            self.add_error("strategy", "Le momentum absolu n’est disponible qu’avec MT5 (Exness).")
        return cleaned

    def save(self, commit=True):
        portfolio = super().save(commit=False)
        portfolio.current_cash = portfolio.initial_cash
        portfolio.total_value = portfolio.initial_cash
        if commit:
            portfolio.save()
            self.save_m2m()
        return portfolio
