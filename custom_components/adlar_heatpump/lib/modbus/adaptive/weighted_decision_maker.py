"""Port van lib/modbus/adaptive/weighted-decision-maker.ts: combineert de adviezen van de PI-regelaar (comfort), de
COP-optimalisatie (efficiëntie), de prijsoptimalisatie (kosten), het gebouwmodel (thermisch) en het uitlopen (coast)
tot één gewogen aanpassing.

Het comfortaandeel is een vast anker (comfort / (comfort + efficiëntie + kosten)); de optimalisaties delen het
overige budget naar hun zekerheid. Een niet-beschikbare optimalisatie geeft haar deel aan de andere optimalisaties,
nooit aan comfort.
"""
from __future__ import annotations

from typing import Any

from ...shared.js_compat import js_round, js_to_fixed_str


def _normalize(priorities: dict) -> dict:
    thermal = priorities.get("thermal")
    total = priorities["comfort"] + priorities["efficiency"] + priorities["cost"] + (thermal or 0)
    return {
        "comfort": priorities["comfort"] / total,
        "efficiency": priorities["efficiency"] / total,
        "cost": priorities["cost"] / total,
        "thermal": thermal / total if thermal else None,
    }


class WeightedDecisionMaker:
    def __init__(self, priorities: dict) -> None:
        self._priorities = _normalize(priorities)

    def combine_actions_with_thermal(self, heating_action: dict | None, cop_action: dict | None,
                                     price_action: dict | None, thermal_action: dict | None,
                                     confidence_metrics: dict, coast_action: dict | None = None) -> dict:
        """Alle adviezen combineren (vijf componenten) met zekerheidsafhankelijke gewichten."""
        reasoning: list[str] = []
        comfort_adjust = (heating_action or {}).get("temperatureAdjustment") or 0
        efficiency_adjust = self._extract_cop_adjustment(cop_action)
        cost_adjust = self._extract_price_adjustment(price_action)
        thermal_adjust = (thermal_action or {}).get("adjustment") or 0

        thermal_priority = self._priorities["thermal"]
        base = {
            "efficiency": self._priorities["efficiency"],
            "cost": self._priorities["cost"],
            "thermal": 0.20 if thermal_priority is None else thermal_priority,
        }

        # Prijsurgentie: verlagen bij hoge prijzen ×2–3, voorverwarmen bij lage prijzen ×1,2–1,5
        cost_multiplier = 1.0
        if price_action:
            if price_action["action"] == "reduce":
                cost_multiplier = 3.0 if price_action["priority"] == "high" else 2.0
            elif price_action["action"] == "preheat":
                cost_multiplier = 1.5 if price_action["priority"] == "high" else 1.2

        coast_adjust = 0 if coast_action is None or coast_action.get("adjustment") is None else coast_action["adjustment"]
        # Uitlopen krijgt alleen gewicht als het werkelijk bijdraagt (aanpassing < 0)
        coast_strength = None if coast_action is None else coast_action.get("strength")
        effective_coast_weight = (0 if coast_strength is None else coast_strength) if coast_adjust < 0 else 0
        existing_scale = 1 - effective_coast_weight
        comfort_anchor = self.get_comfort_anchor()

        raw_efficiency = base["efficiency"] * confidence_metrics["copConfidence"]
        raw_cost = base["cost"] * cost_multiplier * (1.0 if confidence_metrics["priceDataAvailable"] else 0.0)
        raw_thermal = (0 if confidence_metrics.get("thermalExcluded")
                       else base["thermal"] * (1.0 if confidence_metrics["buildingModelConfidence"] >= 0.5 else 0.0))
        raw_sum = raw_efficiency + raw_cost + raw_thermal
        budget = (1 - comfort_anchor) * existing_scale

        weights = {
            "comfort": comfort_anchor * existing_scale,
            "efficiency": (raw_efficiency / raw_sum) * budget if raw_sum > 0 else 0,
            "cost": (raw_cost / raw_sum) * budget if raw_sum > 0 else 0,
            "thermal": (raw_thermal / raw_sum) * budget if raw_sum > 0 else 0,
            "coast": effective_coast_weight,
        }
        pct = {key: js_round(value * 100) for key, value in weights.items()}
        multiplier_str = f"×{js_to_fixed_str(cost_multiplier, 0)}" if cost_multiplier > 1 else ""

        if heating_action:
            reasoning.append(f"Comfort ({pct['comfort']}%): {heating_action['reason']}")
        if cop_action and cop_action["action"] != "maintain":
            reasoning.append(f"Efficiency ({pct['efficiency']}%): {cop_action['reason']}")
        if price_action and price_action["action"] != "maintain":
            reasoning.append(f"Cost ({pct['cost']}%{multiplier_str}): {price_action['reason']}")
        if confidence_metrics.get("thermalExcluded"):
            reasoning.append("Thermal (0%): not used in the positional mode")
        elif thermal_action and thermal_action["adjustment"] != 0:
            reasoning.append(f"Thermal ({pct['thermal']}%): {thermal_action['reason']}")
        elif confidence_metrics["buildingModelConfidence"] < 0.5:
            reasoning.append("⚠️ Thermal (0%): conf <50%, disabled")
        if coast_action:
            reasoning.append(f"Coast ({pct['coast']}%): {coast_action['reason']}")

        breakdown = {
            "comfort": comfort_adjust * weights["comfort"],
            "efficiency": efficiency_adjust * weights["efficiency"],
            "cost": cost_adjust * weights["cost"],
            "thermal": thermal_adjust * weights["thermal"],
            "coast": coast_adjust * weights["coast"],
        }
        final = (breakdown["comfort"] + breakdown["efficiency"] + breakdown["cost"] + breakdown["thermal"]
                 + breakdown["coast"])

        priorities = [a.get("priority") for a in (heating_action, cop_action, price_action, thermal_action,
                                                   coast_action) if a]
        priority = "high" if "high" in priorities else ("medium" if "medium" in priorities else "low")
        return {"finalAdjustment": final, "breakdown": breakdown, "reasoning": reasoning, "priority": priority,
                "effectiveWeights": weights}

    @staticmethod
    def _extract_cop_adjustment(action: dict | None) -> float:
        """De COP-regelaar stuurt de aanvoer; die verhoudt zich ongeveer 1:1 tot het doel."""
        if not action or action["action"] == "maintain":
            return 0
        return -action["magnitude"] if action["action"] == "decrease" else action["magnitude"]

    @staticmethod
    def _extract_price_adjustment(action: dict | None) -> float:
        if not action or action["action"] == "maintain":
            return 0
        return action["magnitude"]

    def set_priorities(self, priorities: dict) -> None:
        self._priorities = _normalize(priorities)

    def get_comfort_anchor(self) -> float:
        """Vast comfortgewicht zonder uitlopen: comfort / (comfort + efficiëntie + kosten)."""
        p = self._priorities
        trio = p["comfort"] + p["efficiency"] + p["cost"]
        return p["comfort"] / trio if trio > 0 else 0.6

    def get_priorities(self) -> dict[str, Any]:
        return dict(self._priorities)

    def destroy(self) -> None:
        self._priorities = {"comfort": 0.6, "efficiency": 0.25, "cost": 0.15, "thermal": None}
