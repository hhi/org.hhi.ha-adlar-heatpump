"""Teksten van het prestatierapport van Tuya: die van Modbus (performance_report_texts.py van de Modbus-port), met de
eigen teksten van lib/tuya/services/performance-report-service.ts voor een actieve storing (een storingscode)."""
import copy

from ...modbus.services.performance_report_texts import TRANSLATIONS as _MODBUS

TRANSLATIONS = copy.deepcopy(_MODBUS)
_FAULT = {
    "nl": ("Storingscode {fault} is actief — zie de storingsmelding van de warmtepomp", "storing {value}"),
    "en": ("Fault code {fault} is active — see the heat pump's fault message", "fault {value}"),
    "de": ("Fehlercode {fault} ist aktiv — siehe Fehlermeldung der Wärmepumpe", "Störung {value}"),
    "fr": ("Le code de défaut {fault} est actif — voir le message de défaut de la pompe à chaleur", "défaut {value}"),
}
for _lang, (_recommendation, _detail) in _FAULT.items():
    TRANSLATIONS[_lang]["recommendations"]["fault_active"] = _recommendation
    TRANSLATIONS[_lang]["detail"]["fault"] = _detail
