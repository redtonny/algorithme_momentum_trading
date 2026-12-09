"""Choix de l'exécuteur d'ordres selon le courtier du portefeuille."""


def get_executor(portfolio):
    if portfolio.uses_mt5:
        from trading.services.mt5_client import get_mt5_executor

        return get_mt5_executor()

    from trading.services import snaptrade_client

    return snaptrade_client.get_trading_executor()
