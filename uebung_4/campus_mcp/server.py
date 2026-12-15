"""Campus-Werkzeuge als MCP-Server.

Dieser Server läuft als eigener Container und bietet seine Werkzeuge über
das Model Context Protocol (MCP) an. Jeder MCP-Client kann sie nutzen:
unser Agent, aber genauso Claude Desktop, Cursor oder der MCP Inspector.

Transport: Streamable HTTP unter http://<host>:8000/mcp

Die Daten sind ausgedacht und liegen in belegung.json und speiseplan.json.
Buchungen liegen bei gesetzter REDIS_URL gemeinsam in Valkey. Ohne diese
Einstellung bleibt der lokale Arbeitsspeicher als Compose-Fallback erhalten.
"""

import json
import os
from datetime import date
from functools import cache
from pathlib import Path

import redis
from mcp.server.fastmcp import FastMCP
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import PlainTextResponse

HIER = Path(__file__).parent
BELEGUNG = json.loads((HIER / "belegung.json").read_text(encoding="utf-8"))
SPEISEPLAN = json.loads((HIER / "speiseplan.json").read_text(encoding="utf-8"))

# Zeitfenster, in denen Seminarräume belegt oder gebucht werden können
SLOTS = ["08:00", "09:45", "11:30", "14:00", "15:45", "17:30"]
WOCHENTAGE = ["montag", "dienstag", "mittwoch", "donnerstag", "freitag", "samstag", "sonntag"]

# Buchungen von Studierenden: {(raum, datum, slot): name}
buchungen: dict[tuple[str, str, str], str] = {}

mcp = FastMCP("campus", host="0.0.0.0", port=8000, stateless_http=True)


@cache
def verbindung() -> redis.Redis | None:
    """Eigener Client im MCP-Container; keine lokalen Ersatzdaten bei Ausfall."""
    url = os.environ.get("REDIS_URL", "")
    return redis.Redis.from_url(url, decode_responses=True, socket_timeout=5) if url else None


def buchungsschluessel(raum: str, datum: str, uhrzeit: str) -> str:
    return f"buchung:{raum}:{datum}:{uhrzeit}"


def _wochentag(datum: str) -> str:
    return WOCHENTAGE[date.fromisoformat(datum).weekday()]


def _belegt(raum: str, datum: str) -> dict[str, str]:
    """Alle belegten Slots eines Raums an einem Datum, mit Grund."""
    plan = BELEGUNG["raeume"].get(raum, {})
    belegt = dict(plan.get(_wochentag(datum), {}))
    r = verbindung()
    if r is not None:
        namen = r.mget([buchungsschluessel(raum, datum, slot) for slot in SLOTS])
        belegt.update({slot: f"gebucht von {name}" for slot, name in zip(SLOTS, namen)
                       if name is not None})
    else:
        for (r_raum, r_datum, slot), name in list(buchungen.items()):
            if r_raum == raum and r_datum == datum:
                belegt[slot] = f"gebucht von {name}"
    return belegt


@mcp.tool()
def raeume_auflisten() -> str:
    """Listet alle Seminarräume, die Studierende zum Lernen buchen können,
    mit Gebäude und Zahl der Plätze."""
    zeilen = [f"{r}: {info['plaetze']} Plätze, {info['ausstattung']}"
              for r, info in BELEGUNG["raeume"].items()]
    return "\n".join(zeilen)


@mcp.tool()
def raum_frei(raum: str, datum: str) -> str:
    """Zeigt, in welchen Zeitfenstern ein Seminarraum an einem Tag frei ist.

    raum: Raumnummer wie O-108 (Gebäude, Bindestrich, Nummer)
    datum: Datum im Format JJJJ-MM-TT, zum Beispiel 2026-11-05
    """
    raum = raum.strip().upper()
    if raum not in BELEGUNG["raeume"]:
        return f"Fehler: Raum {raum} gibt es nicht oder er ist nicht buchbar. Nutze raeume_auflisten."
    try:
        tag = _wochentag(datum)
    except ValueError:
        return f"Fehler: '{datum}' ist kein Datum im Format JJJJ-MM-TT."
    if tag in ("samstag", "sonntag"):
        return f"{raum} ist am {tag} geschlossen."
    belegt = _belegt(raum, datum)
    frei = [s for s in SLOTS if s not in belegt]
    return (f"{raum} am {datum} ({tag}): frei um {', '.join(frei) or 'keinem Slot'}. "
            f"Belegt: {', '.join(f'{s} ({g})' for s, g in sorted(belegt.items())) or 'nichts'}.")


@mcp.tool()
def raum_buchen(raum: str, datum: str, uhrzeit: str, name: str) -> str:
    """Bucht einen freien Seminarraum für eine Person in einem Zeitfenster.

    raum: Raumnummer wie O-108; verfügbare Räume zeigt raeume_auflisten.
    datum: Datum im Format JJJJ-MM-TT, zum Beispiel 2026-11-06.
    uhrzeit: Beginn des Zeitfensters: 08:00, 09:45, 11:30, 14:00, 15:45 oder 17:30.
    name: Name der Person oder Lerngruppe, für die gebucht wird.
    Verändert die Raumbelegung. Ein belegter Slot wird nicht überschrieben.
    Derselbe Slot für denselben Namen bestätigt die bestehende Buchung ohne
    erneute Änderung (idempotent). Ein anderer Name erhält einen Fehler.
    """
    raum = raum.strip().upper()
    if raum not in BELEGUNG["raeume"]:
        return f"Fehler: Raum {raum} gibt es nicht oder er ist nicht buchbar. Nutze raeume_auflisten."
    try:
        datum = date.fromisoformat(datum).isoformat()
        tag = _wochentag(datum)
    except ValueError:
        return f"Fehler: '{datum}' ist kein Datum im Format JJJJ-MM-TT."
    if tag in ("samstag", "sonntag"):
        return f"Fehler: {raum} ist am {tag} geschlossen."
    if uhrzeit not in SLOTS:
        return f"Fehler: Ungültige Uhrzeit. Gültige Zeitfenster: {', '.join(SLOTS)}."
    name = name.strip()
    if not name:
        return "Fehler: Bitte einen Namen für die Buchung angeben."
    # Der feste Stundenplan darf auch durch einen Retry nicht überbucht werden.
    if uhrzeit not in BELEGUNG["raeume"][raum].get(tag, {}):
        r = verbindung()
        if r is not None:
            schluessel = buchungsschluessel(raum, datum, uhrzeit)
            neu = r.set(schluessel, name, nx=True)
            gleicher_name = not neu and r.get(schluessel) == name
        else:
            schluessel = (raum, datum, uhrzeit)
            vorher = buchungen.get(schluessel)
            gleicher_name = buchungen.setdefault(schluessel, name) == name
            neu = vorher is None and gleicher_name
        if neu or gleicher_name:
            zusatz = " Bestehende Buchung unverändert." if not neu else ""
            return f"Gebucht: {raum} am {datum} um {uhrzeit} für {name}.{zusatz}"

    belegt = _belegt(raum, datum)
    frei = [s for s in SLOTS if s not in belegt]
    return (f"Fehler: {raum} ist am {datum} um {uhrzeit} belegt "
            f"({belegt.get(uhrzeit, 'inzwischen vergeben')}). "
            f"Freie Zeitfenster: {', '.join(frei) or 'keine'}.")


@mcp.tool()
def mensa_speiseplan(datum: str) -> str:
    """Speiseplan der Mensa (Gebäude M) für einen Tag, mit Preisen für Studierende.

    datum: Datum im Format JJJJ-MM-TT, zum Beispiel 2026-11-05
    """
    try:
        tag = _wochentag(datum)
    except ValueError:
        return f"Fehler: '{datum}' ist kein Datum im Format JJJJ-MM-TT."
    gerichte = SPEISEPLAN.get(tag)
    if not gerichte:
        return f"Am {tag} ({datum}) hat die Mensa geschlossen."
    return f"Mensa am {tag}, {datum}:\n" + "\n".join(f"- {g}" for g in gerichte)


@mcp.custom_route("/zuruecksetzen", methods=["POST"])
async def zuruecksetzen(request: Request) -> PlainTextResponse:
    """Kein Werkzeug, nur für messen.py: alle Buchungen löschen,
    damit jede Messung mit derselben Raumbelegung startet."""
    buchungen.clear()
    r = verbindung()
    if r is not None:
        schluessel = list(r.scan_iter(match="buchung:*"))
        if schluessel:
            await run_in_threadpool(r.delete, *schluessel)
    return PlainTextResponse("ok")


@mcp.custom_route("/health", methods=["GET"])
async def health(request: Request) -> PlainTextResponse:
    """Readiness/Liveness: HTTP-Prozess und bei aktivem Valkey dessen Verbindung."""
    r = verbindung()
    try:
        if r is not None:
            await run_in_threadpool(r.ping)
        return PlainTextResponse("ok")
    except redis.RedisError:
        return PlainTextResponse("Zustandsspeicher nicht erreichbar", status_code=503)


if __name__ == "__main__":
    mcp.run(transport="streamable-http")
