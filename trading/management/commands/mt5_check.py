from django.core.management.base import BaseCommand, CommandError

from trading.models import Stock
from trading.services.mt5_client import TRADE_MODE_LABELS, get_mt5_executor

METALS = ("XAU", "XAG", "XPT", "XPD")
METAL_NAMES = {"XAU": "Or", "XAG": "Argent", "XPT": "Platine", "XPD": "Palladium"}


class Command(BaseCommand):
    help = (
        "Vérifie la connexion à MetaTrader 5 (Exness) et trouve le nom exact des symboles. "
        "Avec --save, enregistre les instruments pour les portefeuilles en momentum absolu."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "symbols",
            nargs="*",
            default=["XAUUSD", "GBPUSD", "EURUSD", "USDJPY", "GBPJPY"],
            help="Instruments à chercher (par défaut : XAUUSD GBPUSD EURUSD USDJPY GBPJPY).",
        )
        parser.add_argument(
            "--save", action="store_true", help="Enregistre les instruments trouvés en base."
        )

    def handle(self, *args, **options):
        executor = get_mt5_executor()
        try:
            account = executor.connect()
            terminal = executor.mt5.terminal_info()
            mode = TRADE_MODE_LABELS.get(account.trade_mode, str(account.trade_mode))
            self.stdout.write(self.style.SUCCESS("Connexion MT5 établie"))
            self.stdout.write(f"  Compte      : {account.login} ({mode}) sur {account.server}")
            self.stdout.write(f"  Courtier    : {account.company}")
            self.stdout.write(
                f"  Équité      : {account.equity:,.2f} {account.currency}"
                f" · levier 1:{account.leverage}".replace(",", " ")
            )
            algo = bool(terminal and terminal.trade_allowed)
            self.stdout.write(
                "  Algo Trading: "
                + ("activé" if algo else self.style.WARNING("désactivé (bouton « Algo Trading » dans MT5)"))
            )

            missing = []
            for wanted in (symbol.upper() for symbol in options["symbols"]):
                info = self._find_symbol(executor, wanted)
                if info is None:
                    missing.append(wanted)
                    self.stdout.write(self.style.ERROR(f"  {wanted:8} introuvable chez ce courtier"))
                    continue
                self.stdout.write(
                    f"  {wanted:8} -> {info.name:12} contrat {info.trade_contract_size:g} "
                    f"{info.currency_base} · lot min {info.volume_min:g} · pas {info.volume_step:g} "
                    f"· coté en {info.currency_profit}"
                )
                if options["save"]:
                    self._save(wanted, info)

            if options["save"]:
                self.stdout.write(self.style.SUCCESS("Instruments enregistrés."))
            if missing:
                raise CommandError("Symbole(s) introuvable(s) : " + ", ".join(missing))
        except (RuntimeError, ValueError) as error:
            raise CommandError(str(error)) from error
        finally:
            executor.shutdown()

    @staticmethod
    def _find_symbol(executor, wanted):
        """Nom exact chez le courtier : XAUUSD, XAUUSDm, XAUUSD.raw…"""
        mt5 = executor.mt5
        exact = mt5.symbol_info(wanted)
        if exact is not None:
            return exact
        candidates = [
            info for info in (mt5.symbols_get(f"{wanted}*") or ())
            if info.name.upper().startswith(wanted)
        ]
        if not candidates:
            return None
        best = min(candidates, key=lambda info: len(info.name))
        mt5.symbol_select(best.name, True)
        return mt5.symbol_info(best.name) or best

    @staticmethod
    def _save(ticker, info):
        base = ticker[:3]
        is_metal = base in METALS
        Stock.objects.update_or_create(
            ticker=ticker,
            defaults={
                "name": (
                    f"{METAL_NAMES[base]} / {ticker[3:]}" if is_metal
                    else info.description or f"{ticker[:3]}/{ticker[3:]}"
                )[:255],
                "asset_class": "METAL" if is_metal else "FOREX",
                "broker_symbol": info.name,
                "unit_label": "onces" if is_metal else info.currency_base,
                "sector": "Métaux précieux" if is_metal else "Devises",
                "is_active": True,
            },
        )
