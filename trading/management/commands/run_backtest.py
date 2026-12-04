from django.core.management.base import BaseCommand, CommandError

from portfolio.models import Portfolio
from trading.services.backtest_runner import perform_backtest


def _pct(value):
    return f"{value * 100:+.1f} %".replace(".", ",")


class Command(BaseCommand):
    help = (
        "Rejoue la stratégie momentum d'un portefeuille sur l'historique (MT5 ou Massive) "
        "et enregistre les résultats, visibles sur la page Backtest du portefeuille."
    )

    def add_arguments(self, parser):
        parser.add_argument("portfolio_id", type=int)
        parser.add_argument(
            "--years", type=int, default=None,
            help="Années testées (défaut : 10 pour MT5, 2 pour les actions, limité par l'abonnement Massive).",
        )
        parser.add_argument("--cost-bps", type=float, default=2.0, help="Coût par transaction en points de base (défaut 2).")
        parser.add_argument("--no-fetch", action="store_true", help="Utilise seulement les cours déjà en base.")

    def handle(self, *args, **options):
        portfolio = Portfolio.objects.filter(pk=options["portfolio_id"]).first()
        if portfolio is None:
            raise CommandError("Portefeuille introuvable.")
        try:
            run = perform_backtest(
                portfolio,
                years=options["years"],
                fetch=not options["no_fetch"],
                cost_bps=options["cost_bps"],
                say=self.stdout.write,
            )
        except (ValueError, RuntimeError) as error:
            raise CommandError(f"Backtest impossible : {error}") from error

        m, b = run.metrics, run.benchmark_metrics
        self.stdout.write(self.style.SUCCESS(
            f"\nBacktest {portfolio.name} : {run.start_date:%d/%m/%Y} → {run.end_date:%d/%m/%Y}, "
            f"{run.rebalances} rééquilibrages, {run.trades} ordres"
        ))
        rows = [
            ("Rendement annuel", _pct(m["cagr"]), _pct(b["cagr"])),
            ("Volatilité", _pct(m["volatility"]).lstrip("+"), _pct(b["volatility"]).lstrip("+")),
            ("Ratio de Sharpe", f"{m['sharpe']:.2f}".replace(".", ","), f"{b['sharpe']:.2f}".replace(".", ",")),
            ("Pire baisse", _pct(m["max_drawdown"]), _pct(b["max_drawdown"])),
            ("Mois gagnants", f"{m['positive_months'] * 100:.0f} %", f"{b['positive_months'] * 100:.0f} %"),
        ]
        self.stdout.write(f"  {'':18}{'Stratégie':>12}{'Référence':>12}")
        for label, strategy, reference in rows:
            self.stdout.write(f"  {label:18}{strategy:>12}{reference:>12}")
        for note in run.notes:
            self.stdout.write(self.style.WARNING(f"  · {note}"))
