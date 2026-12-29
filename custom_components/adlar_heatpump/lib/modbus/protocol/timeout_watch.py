"""Meldingen over een warmtepomp die niet op tijd antwoordt (alleen in deze integratie, niet in de hoofdrepo).

pymodbus logt elk onbeantwoord verzoek zelf als fout, met de laatste Modbus-berichten erbij. Die lijst deelt het met
alle integraties in Home Assistant, dus onder onze naam verschenen berichten van andere apparaten. Voor onze eigen
verzoeken vervalt die regel (``own_request``); de regels van andere integraties blijven zoals ze zijn.

Eén gemist antwoord is geen probleem: de volgende uitlezing probeert het opnieuw. ``TimeoutWatch`` geeft pas een
waarschuwing als het aanhoudt, één keer tot het een kwartier goed gaat.
"""
from __future__ import annotations

import logging
from collections import Counter, deque
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

WINDOW_MS = 15 * 60_000
THRESHOLD = 10

_OWN_REQUEST: ContextVar[bool] = ContextVar("adlar_heatpump_own_modbus_request", default=False)


class _OwnRequestFilter(logging.Filter):
    """Laat de foutregel van pymodbus weg voor een verzoek van deze integratie, behalve als pymodbus op debug staat."""

    def filter(self, record: logging.LogRecord) -> bool:
        return (not _OWN_REQUEST.get() or record.levelno < logging.ERROR
                or logging.getLogger(record.name).isEnabledFor(logging.DEBUG))


logging.getLogger("pymodbus.logging").addFilter(_OwnRequestFilter())


@contextmanager
def own_request() -> Iterator[None]:
    """Markeer een verzoek als dat van deze integratie."""
    token = _OWN_REQUEST.set(True)
    try:
        yield
    finally:
        _OWN_REQUEST.reset(token)


_TEXTS = {
    "nl": ("De warmtepomp antwoordde het afgelopen kwartier {count} keer niet op tijd. De volgende uitlezing probeert "
           "het opnieuw; tot dan blijven de laatste waarden staan. Zonder antwoord bleven: {blocks}."),
    "en": ("The heat pump did not answer in time {count} times in the past 15 minutes. The next reading tries again; "
           "until then the last values remain. Left unanswered: {blocks}."),
    "de": ("Die Wärmepumpe hat in den letzten 15 Minuten {count} Mal nicht rechtzeitig geantwortet. Die nächste "
           "Abfrage versucht es erneut; bis dahin bleiben die letzten Werte stehen. Unbeantwortet blieben: {blocks}."),
    "fr": ("La pompe à chaleur n'a pas répondu à temps {count} fois au cours des 15 dernières minutes. La prochaine "
           "lecture réessaie ; d'ici là, les dernières valeurs restent affichées. Sans réponse : {blocks}."),
}


class TimeoutWatch:
    """Telt gemiste antwoorden per registerblok over het laatste kwartier."""

    def __init__(self) -> None:
        self._missed: deque[tuple[int, int]] = deque()  # (tijdstip in ms, startadres van het blok)
        self._warned = False

    def missed(self, block_start: int, now: int) -> bool:
        """Registreer een gemist antwoord; True als het nu tijd is voor de waarschuwing."""
        while self._missed and now - self._missed[0][0] >= WINDOW_MS:
            self._missed.popleft()
        if not self._missed:
            self._warned = False
        self._missed.append((now, block_start))
        if self._warned or len(self._missed) < THRESHOLD:
            return False
        self._warned = True
        return True

    def message(self, language: str) -> str:
        blocks = Counter(start for _, start in self._missed).most_common()
        return _TEXTS.get(language, _TEXTS["en"]).format(
            count=len(self._missed), blocks=", ".join(f"register 0x{start:04x} ({n}×)" for start, n in blocks))
