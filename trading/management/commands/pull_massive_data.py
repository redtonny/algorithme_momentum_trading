from datetime import date

from django.core.management.base import BaseCommand

from trading.services.massive_client import MassiveApiClient


class Command(BaseCommand):
    help = "Teste l'accès Massive : affiche les prix à 12 mois et à 1 mois de quelques tickers."

    def add_arguments(self, parser):
        parser.add_argument(
            "tickers", nargs="*", default=["AAPL", "NVDA"], help="Tickers à tester."
        )
        parser.add_argument(
            "--date",
            type=date.fromisoformat,
            default=None,
            help="Date de calcul AAAA-MM-JJ (par défaut : aujourd'hui).",
        )

    def handle(self, *args, **options):
        client = MassiveApiClient()
        tickers = [ticker.upper() for ticker in options["tickers"]]
        result = client.fetch_bulk_momentum_data(tickers, options["date"])
        for ticker, prices in result.items():
            self.stdout.write(
                f"{ticker}: 12 mois = {prices['price_12m']}, 1 mois = {prices['price_1m']}"
            )
