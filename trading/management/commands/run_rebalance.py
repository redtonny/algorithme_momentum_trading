from datetime import date

from django.core.management.base import BaseCommand, CommandError

from portfolio.models import Portfolio
from trading.services.strategy_engine import get_strategy_engine


class Command(BaseCommand):
    help = (
        "Exécute la stratégie momentum de bout en bout pour un portefeuille : "
        "scores, quintiles, signaux, puis ordres via SnapTrade."
    )

    def add_arguments(self, parser):
        parser.add_argument("portfolio_id", type=int, help="Identifiant du portefeuille.")
        parser.add_argument(
            "--date",
            type=date.fromisoformat,
            default=None,
            help="Date de calcul AAAA-MM-JJ (par défaut : aujourd'hui).",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="Ignore la fréquence de rééquilibrage (REBALANCE_FREQUENCY).",
        )

    def handle(self, *args, **options):
        portfolio = Portfolio.objects.filter(
            pk=options["portfolio_id"], is_active=True
        ).first()
        if portfolio is None:
            raise CommandError("Portefeuille actif introuvable.")

        strategy = get_strategy_engine(portfolio)
        validation = strategy.validate_strategy_setup()
        for warning in validation["warnings"]:
            self.stdout.write(self.style.WARNING(warning))
        if not validation["is_valid"]:
            raise CommandError("Configuration incomplète : " + " ; ".join(validation["issues"]))

        if not options["force"] and not strategy.should_rebalance():
            self.stdout.write("Pas de rééquilibrage nécessaire pour le moment (utilise --force).")
            return

        try:
            event = strategy.execute_rebalance(options["date"])
        except Exception as error:
            raise CommandError(f"Rééquilibrage échoué : {error}") from error

        self.stdout.write(
            self.style.SUCCESS(
                f"Rééquilibrage terminé : {event.total_stocks_analyzed} titres analysés, "
                f"{event.buy_signals_generated} achat(s), {event.sell_signals_generated} vente(s), "
                f"valeur du portefeuille {event.total_portfolio_value}."
            )
        )
