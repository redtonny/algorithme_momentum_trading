"""État de la séance de la Bourse de New York, affiché en heure de Paris."""
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

NEW_YORK = ZoneInfo("America/New_York")
PARIS = ZoneInfo("Europe/Paris")
OPEN, CLOSE = time(9, 30), time(16, 0)
DAYS = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"]


def market_status(now=None):
    """Séance régulière du NYSE (9h30–16h00 à New York), hors jours fériés."""
    now = (now or datetime.now(tz=NEW_YORK)).astimezone(NEW_YORK)
    is_weekday = now.weekday() < 5
    if is_weekday and OPEN <= now.time() < CLOSE:
        close_paris = datetime.combine(now.date(), CLOSE, NEW_YORK).astimezone(PARIS)
        return {"is_open": True, "label": f"Bourse de New York ouverte jusqu’à {close_paris:%H:%M}"}

    next_day = now.date()
    if not is_weekday or now.time() >= CLOSE:
        next_day += timedelta(days=1)
    while next_day.weekday() >= 5:
        next_day += timedelta(days=1)
    open_paris = datetime.combine(next_day, OPEN, NEW_YORK).astimezone(PARIS)
    if next_day == now.date():
        when = "aujourd’hui"
    elif next_day == now.date() + timedelta(days=1):
        when = "demain"
    else:
        when = DAYS[next_day.weekday()]
    return {"is_open": False, "label": f"Bourse de New York fermée, ouverture {when} à {open_paris:%H:%M}"}


def desk(request):
    return {"market": market_status()}
