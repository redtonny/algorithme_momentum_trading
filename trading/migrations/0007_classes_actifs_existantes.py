from django.db import migrations

METALS = ("XAU", "XAG", "XPT", "XPD")


def classer_actifs_existants(apps, schema_editor):
    """Les tickers or/devises déjà en base sortent du classement des actions.

    « C:… » vient de Massive (devises et métaux), et XAUUSD avait été saisi
    comme une action dans le formulaire des signaux.
    """
    Stock = apps.get_model("trading", "Stock")
    for stock in Stock.objects.filter(asset_class="EQUITY"):
        symbol = stock.ticker.upper().removeprefix("C:")
        is_massive_fx = stock.ticker.upper().startswith("C:")
        looks_like_pair = len(symbol) == 6 and symbol.isalpha() and symbol[3:] in {"USD", "EUR", "GBP", "JPY", "CHF"}
        if not (is_massive_fx or looks_like_pair):
            continue
        is_metal = symbol[:3] in METALS or "gold" in stock.name.lower()
        stock.asset_class = "METAL" if is_metal else "FOREX"
        stock.unit_label = "onces" if is_metal else symbol[:3]
        stock.save(update_fields=["asset_class", "unit_label"])


class Migration(migrations.Migration):
    dependencies = [
        ("trading", "0006_rebalanceevent_portfolio_stock_asset_class_and_more"),
    ]

    operations = [
        migrations.RunPython(classer_actifs_existants, migrations.RunPython.noop),
    ]
