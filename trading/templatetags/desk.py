"""Filtres d'affichage au format français : montants, pourcentages, quantités."""
from decimal import Decimal, InvalidOperation

from django import template

register = template.Library()

NARROW_NBSP = " "  # espace fine insécable, séparateur de milliers en français
NBSP = " "


def _to_decimal(value):
    if value in (None, ""):
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def _group(number: Decimal, decimals: int) -> str:
    text = f"{abs(number):,.{decimals}f}"
    integer, _, fraction = text.partition(".")
    integer = integer.replace(",", NARROW_NBSP)
    return f"{integer},{fraction}" if fraction else integer


@register.filter
def money(value, decimals=2):
    """99929.99 -> « 99 929,99 $ »"""
    number = _to_decimal(value)
    if number is None:
        return "—"
    sign = "−" if number < 0 else ""
    return f"{sign}{_group(number, int(decimals))}{NBSP}$"


@register.filter
def signed_money(value):
    """-70 -> « −70,00 $ », 12 -> « +12,00 $ »"""
    number = _to_decimal(value)
    if number is None:
        return "—"
    sign = "+" if number > 0 else ("−" if number < 0 else "")
    return f"{sign}{_group(number, 2)}{NBSP}$"


@register.filter
def pct(value, decimals=1):
    """Ratio -> pourcentage signé : 1.2238 -> « +122,4 % »"""
    number = _to_decimal(value)
    if number is None:
        return "—"
    number *= 100
    sign = "+" if number > 0 else ("−" if number < 0 else "")
    return f"{sign}{_group(number, int(decimals))}{NBSP}%"


@register.filter
def plain_pct(value, decimals=1):
    """Pourcentage déjà exprimé en % : 13.21 -> « 13,2 % », -13.21 -> « −13,2 % »"""
    number = _to_decimal(value)
    if number is None:
        return "—"
    sign = "−" if number < 0 else ""
    return f"{sign}{_group(number, int(decimals))}{NBSP}%"


@register.filter
def qty(value):
    """Quantité d'actions, décimales seulement si fractionnaire : 1.250000 -> « 1,25 »"""
    number = _to_decimal(value)
    if number is None:
        return "—"
    number = number.normalize()
    decimals = max(0, -number.as_tuple().exponent) if number != number.to_integral() else 0
    return _group(number, min(decimals, 4))


@register.filter
def tone(value):
    """Classe CSS selon le signe : gain, loss ou flat."""
    number = _to_decimal(value)
    if number is None or number == 0:
        return "flat"
    return "gain" if number > 0 else "loss"
