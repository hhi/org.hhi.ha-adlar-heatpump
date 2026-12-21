"""Port van lib/aurora3/services/cop-calculator.ts: de COP-calculator van lib/shared zonder methode 4
(`refrigerant_circuit`, koudemiddelcircuit uit druk en temperatuur).

Verder gelijk aan lib/shared/services/cop-calculator.ts (de hulpfunctie `waterDeltaT` rekent hetzelfde als
`outletTemp - inletTemp`; tests/test_aurora3_shared_sources.py). Gevolgen van het ontbreken van methode 4:
  - de automatische keuze slaat haar over;
  - `forceMethod: 'refrigerant_circuit'` geeft het resultaat voor een onbekende methode;
  - de diagnose noemt `no_refrigerant_circuit_data` niet;
  - de beschrijving van de methode is "Unknown calculation method".
De constanten zijn die van Aurora III; de waarden die de calculator gebruikt zijn gelijk aan die van Tuya en Modbus.
"""
from __future__ import annotations

from ...shared.services.cop_calculator import COPCalculator as _SharedCOPCalculator


class COPCalculator(_SharedCOPCalculator):
    @staticmethod
    def _can_use_refrigerant_circuit(d: dict) -> bool:  # noqa: ARG004
        return False

    @classmethod
    def _calculate_with_method(cls, data: dict, method: str, config: dict) -> dict:
        if method != "refrigerant_circuit":
            return super()._calculate_with_method(data, method, config)
        result = {
            "cop": 0, "method": "insufficient_data", "confidence": "low", "isOutlier": False,
            "diagnosticInfo": {"primaryIssue": "unknown_method",
                               "troubleshootingHint": f"Invalid COP calculation method: {method}"},
            "dataSources": {},
        }
        if config.get("enableOutlierDetection") is not False:
            cls._detect_outliers(result, config.get("customOutlierThresholds"))
        return result

    @classmethod
    def _generate_diagnostic_info(cls, d: dict) -> dict:
        info = super()._generate_diagnostic_info(d)
        info["secondaryIssues"] = [issue for issue in info["secondaryIssues"] if issue != "no_refrigerant_circuit_data"]
        return info

    @staticmethod
    def get_method_description(method: str) -> str:
        if method == "refrigerant_circuit":
            return "Unknown calculation method"
        return _SharedCOPCalculator.get_method_description(method)


__all__ = ["COPCalculator"]
