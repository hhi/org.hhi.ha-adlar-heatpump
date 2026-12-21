"""Wijzigingslog, registercache en antwoordstatistiek (GET /api/register-changelog, /api/register-cache en
/api/modbus-stats van het expertdashboard) tegen de uitvoer van de hoofdrepo op dezelfde invoer
(tests/golden/dashboard_routes.json, gemaakt door tools/golden_hoofdrepo.ts)."""
from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from custom_components.adlar_heatpump.lib.modbus.services.register_actions import RegisterActionError, RegisterActions

GOLDEN = json.loads((Path(__file__).parent / "golden" / "dashboard_routes.json").read_text())
INPUT = GOLDEN["input"]


def actions(scale: str) -> RegisterActions:
    logs = {mode: dict((addr, entry) for addr, entry in entries) for mode, entries in INPUT["logs"].items()}
    return RegisterActions(
        get_temperature_scale=lambda: scale,
        get_register_cache=lambda: dict((addr, value) for addr, value in INPUT["cache"]),
        get_parameter_ranges=lambda: INPUT["ranges"],
        get_change_log=lambda mode: logs[mode or "poll"],
        get_response_stats=lambda: INPUT["stats"],
    )


@pytest.mark.parametrize("case", GOLDEN["routes"], ids=lambda c: f"{c['scale']}-{c['url']}")
def test_route_matches_hoofdrepo(case):
    url = urlparse(case["url"])
    service = actions(case["scale"])
    match url.path:
        case "/api/register-changelog":
            result = service.get_register_changelog(parse_qs(url.query).get("mode", [None])[0])
        case "/api/register-cache":
            result = service.get_register_cache()
        case "/api/modbus-stats":
            result = service.get_modbus_stats()
    assert result == case["result"]


def test_routes_without_callback_are_not_connected():
    service = RegisterActions()
    for route in (service.get_register_changelog, service.get_register_cache, service.get_modbus_stats):
        with pytest.raises(RegisterActionError, match="Not connected") as err:
            route()
        assert err.value.status == 503
