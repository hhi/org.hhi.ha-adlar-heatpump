"""De installateurspagina met P-parameters: lezen, wijzigen na bevestiging en teruglezen, tegen de nep-Aurora II."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import EVENT_DATA_ENTRY_FLOW_PROGRESSED, FlowResultType, InvalidData
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from custom_components.adlar_heatpump import config_flow, p_reading
from custom_components.adlar_heatpump.config_flow import P_PARAMETERS_BY_STEP
from custom_components.adlar_heatpump.lib.modbus.protocol import modbus_tcp_service
from custom_components.adlar_heatpump.lib.modbus.protocol.modbus_tcp_service import ModbusResponseMismatchError
from custom_components.adlar_heatpump.lib.modbus.services import modbus_connection_service
from custom_components.adlar_heatpump.lib.modbus.services.register_actions import RegisterActionError
from custom_components.adlar_heatpump.p_parameters import P_GROUPS, P_HINTS, P_START

from . import test_aurora3_integration, test_tuya_integration
from .fake_adlar import FakeAdlar
from .fake_adlar3 import FakeAdlar3
from .test_integration import make_entry, wait_for
from .test_tuya_integration import tuya_entry

adlar3 = test_aurora3_integration.adlar3
fake = test_tuya_integration.fake
_tuya = test_tuya_integration._tuya

TRANSLATIONS = Path(config_flow.__file__).parent / "translations"
P26, P30, P32, P35, P36 = (P_START + number for number in (26, 30, 32, 35, 36))
DEFROST = {30: 0, 31: 45, 32: 0x10000 - 5, 35: 10, 36: 12}


@pytest.fixture(autouse=True)
def _quick(enable_custom_integrations, monkeypatch):
    monkeypatch.setattr(modbus_connection_service, "INITIAL_CONNECT_DELAY_MS", 0)
    monkeypatch.setattr(config_flow, "P_READ_BACK_DELAY_S", 0)


@pytest.fixture
async def entry(hass: HomeAssistant, adlar: FakeAdlar):
    for number, value in DEFROST.items():
        adlar.set(P_START + number, value)
    config_entry = make_entry(adlar)
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await wait_for(hass, "number.adlar_heatpump_modbus_target_temperature", "45")
    return config_entry


@pytest.fixture
def writes(adlar: FakeAdlar, monkeypatch):
    """De schrijfacties die de warmtepomp ontvangt."""
    received: list[tuple[int, int]] = []
    original = adlar.device.async_setValues

    async def record(func_code, address, values):
        received.append((address, values[0]))
        return await original(func_code, address, values)

    monkeypatch.setattr(adlar.device, "async_setValues", record)
    return received


async def start_step(hass: HomeAssistant, entry, step: str):
    flow = hass.config_entries.options
    result = await flow.async_init(entry.entry_id)
    assert result["menu_options"][-1] == "p_parameters"
    result = await flow.async_configure(result["flow_id"], {"next_step_id": "p_parameters"})
    assert result["type"] is FlowResultType.MENU
    assert result["menu_options"] == list(P_GROUPS)
    return await flow.async_configure(result["flow_id"], {"next_step_id": step})


async def open_step(hass: HomeAssistant, entry, step: str):
    result = await start_step(hass, entry, step)
    assert result["type"] is FlowResultType.SHOW_PROGRESS
    await hass.async_block_till_done()
    return await hass.config_entries.options.async_configure(result["flow_id"])


def shown(result) -> dict:
    return {str(key): key.default() for key in result["data_schema"].schema}


async def submit(hass: HomeAssistant, result, data: dict):
    return await hass.config_entries.options.async_configure(result["flow_id"], data)


def test_the_parameters_are_those_of_the_register_map():
    numbers = [number for group in P_GROUPS.values() for number in group]
    assert len(numbers) == len(set(numbers)) == 33
    assert set(P_HINTS) <= set(numbers)
    for step, group in P_GROUPS.items():
        for number, parameter in zip(group, P_PARAMETERS_BY_STEP[step], strict=True):
            assert int(parameter.label[1:]) == number
            assert parameter.address == P_START + number
            assert parameter.min < parameter.max


@pytest.mark.parametrize("lang", ["en", "nl", "de", "fr"])
def test_every_field_menu_and_error_has_a_text(lang):
    options = json.loads((TRANSLATIONS / f"{lang}.json").read_text())["options"]
    assert options["step"]["init"]["menu_options"]["p_parameters"]
    assert set(options["step"]["p_parameters"]["menu_options"]) == set(P_GROUPS)
    assert options["step"]["p_parameters"]["menu_option_descriptions"] == {
        step: ", ".join(parameter.label for parameter in parameters)
        for step, parameters in P_PARAMETERS_BY_STEP.items()}
    for step, parameters in P_PARAMETERS_BY_STEP.items():
        fields = {parameter.field for parameter in parameters}
        assert set(options["step"][step]["data"]) == set(options["step"][step]["data_description"]) == fields
        assert "{" not in options["step"][step]["description"]
        for parameter in parameters:
            assert parameter.name in options["step"][step]["data"][parameter.field]
            for bound in (parameter.min, parameter.max):
                assert str(bound) in options["step"][step]["data_description"][parameter.field]
    assert "{changes}" in options["step"]["p_confirm"]["description"]
    assert {"p_whole_number", "p_out_of_range", "p_not_confirmed", "p_not_written"} <= set(options["error"])
    assert "{unread}" in options["error"]["p_unread"]
    assert "{unread}" in options["error"]["p_unsupported"]
    assert options["step"]["p_read"]["title"]
    assert all("{read}" in message and "{total}" in message for message in options["progress"].values())
    assert "{unread}" in options["progress"]["p_reading_with_errors"]
    assert options["abort"]["p_not_read"]


async def test_progress_reports_register_counts_without_restarting_reads(hass, entry, adlar, writes, monkeypatch):
    del adlar.device.registers[P35]
    queried: list[str] = []
    held = {"P31": asyncio.Event(), "P36": asyncio.Event()}
    started = {label: asyncio.Event() for label in held}
    progressed: list[str] = []

    @callback
    def record_progress(event):
        progressed.append(event.data["flow_id"])

    hass.bus.async_listen(EVENT_DATA_ENTRY_FLOW_PROGRESSED, record_progress)
    original = p_reading.read_p_parameter

    async def hold_read(actions, parameter):
        queried.append(parameter.label)
        if parameter.label in held:
            started[parameter.label].set()
            await held[parameter.label].wait()
        return await original(actions, parameter)

    monkeypatch.setattr(p_reading, "read_p_parameter", hold_read)
    result = await start_step(hass, entry, "p_defrost")
    assert result["type"] is FlowResultType.SHOW_PROGRESS
    assert result["step_id"] == "p_read"
    assert result["description_placeholders"] == {"read": "0", "total": "5"}
    flow_id = result["flow_id"]
    flow = hass.config_entries.options
    try:
        await asyncio.wait_for(started["P31"].wait(), 5)
        await asyncio.sleep(0)
        assert flow_id in progressed
        result = await flow.async_configure(flow_id)
        assert result["description_placeholders"] == {"read": "1", "total": "5"}
        held["P31"].set()
        await asyncio.wait_for(started["P36"].wait(), 5)
        result = await flow.async_configure(flow_id)
        assert result["progress_action"] == "p_reading_with_errors"
        assert result["description_placeholders"] == {"read": "3", "total": "5", "unread": "1"}
        assert queried == ["P30", "P31", "P32", "P35", "P36"]
    finally:
        for gate in held.values():
            gate.set()
    await hass.async_block_till_done()
    result = await flow.async_configure(flow_id)
    assert result["errors"] == {"base": "p_unsupported"}
    assert result["description_placeholders"] == {"unread": "P35"}
    assert list(shown(result)) == ["p30", "p31", "p32", "p36"]
    assert writes == []


async def test_closing_progress_cancels_the_read_task(hass, entry, writes, monkeypatch):
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def hold_read(actions, parameter):
        try:
            started.set()
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr(p_reading, "read_p_parameter", hold_read)
    result = await start_step(hass, entry, "p_defrost")
    try:
        await asyncio.wait_for(started.wait(), 5)
    finally:
        hass.config_entries.options.async_abort(result["flow_id"])
    await asyncio.wait_for(cancelled.wait(), 5)
    assert writes == []


@pytest.mark.parametrize("step", P_GROUPS)
async def test_every_group_opens_and_closes_without_writing(hass, entry, writes, step):
    result = await open_step(hass, entry, step)
    assert result["type"] is FlowResultType.FORM
    assert set(shown(result)) == {parameter.field for parameter in P_PARAMETERS_BY_STEP[step]}
    assert not result["errors"]
    options = dict(entry.options)
    result = await submit(hass, result, shown(result))  # ook met waarden buiten het bereik (0 in de nep-pomp)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert dict(entry.options) == options
    assert writes == []


async def test_only_changed_values_are_written_after_confirmation(hass, adlar, entry, writes):
    result = await open_step(hass, entry, "p_defrost")
    values = shown(result)
    assert values == {"p30": 0, "p31": 45, "p32": -5, "p35": 10, "p36": 12}
    result = await submit(hass, result, {**values, "p32": -7, "p36": 15})
    assert result["step_id"] == "p_confirm"
    assert result["description_placeholders"]["changes"] == (
        "- **P32 – Defrost entry coil temp**: -5 °C → -7 °C\n- **P36 – Defrost exit coil temp**: 12 °C → 15 °C")
    assert writes == []

    result = await submit(hass, result, {"confirm": False})
    assert result["errors"] == {"confirm": "p_not_confirmed"}
    assert writes == []

    device = entry.runtime_data.device
    options = dict(entry.options)
    result = await submit(hass, result, {"confirm": True})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert writes == [(P32, 0x10000 - 7), (P36, 15)]
    assert adlar.get(P32) == 0x10000 - 7
    assert dict(entry.options) == options
    assert entry.runtime_data.device is device
    assert shown(await open_step(hass, entry, "p_defrost"))["p32"] == -7


@pytest.mark.parametrize(("value", "error"), [(4, "p_out_of_range"), (-1, "p_out_of_range"), (1.5, "p_whole_number")])
async def test_a_wrong_value_stays_on_the_screen(hass, adlar, entry, writes, value, error):
    adlar.set(P30, 0x10000 - 2)  # buiten het bereik 0–3, dus het veld laat vanaf -2 toe
    if value == 4:
        adlar.set(P30, 5)
    result = await open_step(hass, entry, "p_defrost")
    result = await submit(hass, result, {**shown(result), "p30": value})
    assert result["step_id"] == "p_defrost"
    assert result["errors"] == {"p30": error}
    assert shown(result)["p30"] == value
    assert writes == []


async def test_an_unknown_register_is_left_out_with_a_message(hass, adlar, entry, writes):
    del adlar.device.registers[P32]
    result = await open_step(hass, entry, "p_defrost")
    assert "p32" not in shown(result)
    assert result["errors"] == {"base": "p_unsupported"}
    assert result["description_placeholders"] == {"unread": "P32"}
    # De melding houdt het wijzigen van de andere waarden niet tegen
    result = await submit(hass, result, {**shown(result), "p36": 15})
    assert result["step_id"] == "p_confirm"
    result = await submit(hass, result, {"confirm": True})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert len(writes) == 1


async def test_a_refused_value_stays_and_can_be_retried(hass, adlar, entry, monkeypatch):
    original = adlar.device.async_setValues
    ignored = {P36}

    async def ignore(func_code, address, values):
        if address in ignored:
            return None  # wel een antwoord, maar de waarde verandert niet
        return await original(func_code, address, values)

    monkeypatch.setattr(adlar.device, "async_setValues", ignore)
    result = await open_step(hass, entry, "p_defrost")
    result = await submit(hass, result, {**shown(result), "p32": -7, "p36": 15})
    result = await submit(hass, result, {"confirm": True})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "p_not_written"}
    assert result["description_placeholders"]["changes"] == "- **P36 – Defrost exit coil temp**: 12 °C → 15 °C"
    assert adlar.get(P32) == 0x10000 - 7

    ignored.clear()
    result = await submit(hass, result, {"confirm": True})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert adlar.get(P36) == 15


NO_RESPONSE = TimeoutError("Timeout: No response received after 0 retries, continue with next request")
WRONG_RESPONSE = ModbusResponseMismatchError("Modbus response mismatch: FC03 0x0120 (1 gevraagd, 19 ontvangen)", {})


@pytest.fixture
def failing(monkeypatch):
    """Laat leespogingen mislukken: {P-nummer: fouten voor de eerste pogingen}. Geeft ook de pogingen terug."""
    failures: dict[str, list[Exception]] = {}
    attempts: list[str] = []
    original = p_reading.read_p_parameter

    async def read(actions, parameter):
        attempts.append(parameter.label)
        if failures.get(parameter.label):
            cause = failures[parameter.label].pop(0)
            raise RegisterActionError(500, str(cause)) from cause
        return await original(actions, parameter)

    monkeypatch.setattr(p_reading, "read_p_parameter", read)
    return failures, attempts


@pytest.mark.parametrize("cause", [NO_RESPONSE, WRONG_RESPONSE])
async def test_one_missed_response_is_read_again(hass, entry, writes, failing, cause):
    failures, attempts = failing
    failures["P32"] = [cause]
    result = await open_step(hass, entry, "p_defrost")
    assert not result["errors"]
    assert shown(result) == {"p30": 0, "p31": 45, "p32": -5, "p35": 10, "p36": 12}
    assert attempts == ["P30", "P31", "P32", "P32", "P35", "P36"]
    assert writes == []


async def test_silent_registers_are_left_out_and_the_rest_is_read(hass, entry, failing):
    failures, attempts = failing
    failures.update(P31=[NO_RESPONSE] * 2, P35=[NO_RESPONSE] * 2)  # niet na elkaar: P32 antwoordt wel
    result = await open_step(hass, entry, "p_defrost")
    assert list(shown(result)) == ["p30", "p32", "p36"]
    assert result["errors"] == {"base": "p_unread"}
    assert result["description_placeholders"] == {"unread": "P31, P35"}
    assert attempts == ["P30", "P31", "P31", "P32", "P35", "P35", "P36"]


async def test_two_silent_registers_in_a_row_stop_the_reading(hass, entry, failing):
    failures, attempts = failing
    failures.update(P31=[NO_RESPONSE] * 2, P32=[NO_RESPONSE] * 2)
    result = await open_step(hass, entry, "p_defrost")
    assert list(shown(result)) == ["p30"]
    assert result["errors"] == {"base": "p_unread"}
    assert result["description_placeholders"] == {"unread": "P31, P32, P35, P36"}
    assert attempts == ["P30", "P31", "P31", "P32", "P32"]


async def test_a_heat_pump_that_never_responds_does_not_open_the_page(hass, entry, failing):
    failures, attempts = failing
    failures.update({parameter.label: [NO_RESPONSE] * 2 for parameter in P_PARAMETERS_BY_STEP["p_defrost"]})
    result = await open_step(hass, entry, "p_defrost")
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "p_not_read"
    assert attempts == ["P30", "P30", "P31", "P31"]


@pytest.mark.parametrize("message", ["Modbus session closed", "Connection refused or timeout: heat-pump:502"])
async def test_a_lost_connection_is_not_tried_again(hass, entry, failing, message):
    failures, attempts = failing
    failures["P31"] = [ConnectionError(message)]
    result = await open_step(hass, entry, "p_defrost")
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "p_not_read"
    assert attempts == ["P30", "P31"]


async def test_a_missed_response_after_writing_is_read_again(hass, adlar, entry, failing, writes):
    failures, _ = failing
    result = await open_step(hass, entry, "p_defrost")
    result = await submit(hass, result, {**shown(result), "p36": 15})
    failures["P36"] = [NO_RESPONSE]
    result = await submit(hass, result, {"confirm": True})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert writes == [(P36, 15)]  # alleen het lezen is herhaald


@pytest.fixture
def short_timeout(monkeypatch):
    client = modbus_tcp_service.AsyncModbusTcpClient
    monkeypatch.setattr(modbus_tcp_service, "AsyncModbusTcpClient",
                        lambda *args, **kwargs: client(*args, **{**kwargs, "timeout": 0.3}))


async def test_a_request_the_heat_pump_ignores_is_sent_again(hass, short_timeout, adlar, entry, monkeypatch):
    """Dezelfde fout van begin tot eind: de nep-warmtepomp antwoordt de eerste keer te laat op P32."""
    original = adlar.device.async_getValues
    answered_late = asyncio.Event()
    requests: list[int] = []

    async def ignore_first(func_code, address, count=1):
        if (address, count) == (P32, 1):
            requests.append(address)
            if len(requests) == 1:
                await asyncio.sleep(0.6)
                answered_late.set()
        return await original(func_code, address, count)

    monkeypatch.setattr(adlar.device, "async_getValues", ignore_first)
    result = await open_step(hass, entry, "p_defrost")
    assert not result["errors"]
    assert shown(result) == {"p30": 0, "p31": 45, "p32": -5, "p35": 10, "p36": 12}
    assert len(requests) == 2
    await asyncio.wait_for(answered_late.wait(), 5)


async def test_without_a_connection_the_page_does_not_open(hass, adlar, entry):
    await adlar.stop()
    result = await open_step(hass, entry, "p_defrost")
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "p_not_read"


async def test_connection_lost_before_writing_changes_nothing(hass, adlar, entry):
    result = await open_step(hass, entry, "p_defrost")
    result = await submit(hass, result, {**shown(result), "p36": 15})
    await adlar.stop()
    result = await submit(hass, result, {"confirm": True})
    assert result["errors"] == {"base": "p_not_written"}
    assert adlar.get(P36) == 12


async def test_not_loaded_entry_does_not_open_the_page(hass, entry):
    assert await hass.config_entries.async_unload(entry.entry_id)
    result = await open_step(hass, entry, "p_defrost")
    assert result["reason"] == "p_not_read"


async def test_other_drivers_do_not_have_the_page(hass, adlar3: FakeAdlar3, fake, monkeypatch):
    aurora3 = await test_aurora3_integration.setup_aurora3(hass, adlar3)
    tuya = tuya_entry(fake, monkeypatch)
    tuya.add_to_hass(hass)
    assert await hass.config_entries.async_setup(tuya.entry_id)
    await wait_for(hass, "number.adlar_heatpump_tuya_target_temperature", "45")
    for config_entry in (aurora3, tuya):
        result = await hass.config_entries.options.async_init(config_entry.entry_id)
        assert "p_parameters" not in result["menu_options"]
        assert "compressor_counters" in result["menu_options"]


async def test_heating_limits_are_written_within_their_own_range(hass, entry, adlar, writes):
    p110, p111 = P_START + 110, P_START + 111
    adlar.set(p110, 50)
    adlar.set(p111, 15)
    result = await open_step(hass, entry, "p_temperature")
    assert {field: shown(result)[field] for field in ("p110", "p111")} == {"p110": 50, "p111": 15}

    values = shown(result)
    for outside in ({"p110": 81}, {"p110": 29}, {"p111": 31}, {"p111": 14}):
        with pytest.raises(InvalidData):
            await submit(hass, result, {**values, **outside})
    result = await submit(hass, result, {**values, "p110": 55, "p111": 18})
    assert result["step_id"] == "p_confirm"
    assert writes == []
    result = await submit(hass, result, {"confirm": True})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert writes == [(p110, 55), (p111, 18)]


async def overview(hass: HomeAssistant, entry, **data) -> dict:
    return await hass.services.async_call(
        "adlar_heatpump", "get_p_parameters", {"config_entry_id": entry.entry_id, **data},
        blocking=True, return_response=True)


def by_label(result: dict) -> dict:
    return {parameter["label"]: parameter for group in result["groups"] for parameter in group["parameters"]}


async def test_overview_gives_every_value_in_groups_without_reading(hass, entry, adlar, writes, monkeypatch):
    p32, p110 = P_START + 32, P_START + 110
    await overview(hass, entry, refresh=True)

    async def no_read(actions, parameter):
        raise AssertionError("het overzicht mag de warmtepomp niet bevragen")

    with monkeypatch.context() as patch:
        patch.setattr(p_reading, "read_p_parameter", no_read)
        adlar.set(p110, 57)
        hass.config.language = "nl"
        result = await overview(hass, entry)
    assert result["unread"] == []
    assert [group["id"] for group in result["groups"]] == list(P_GROUPS)
    assert result["groups"][1]["title"] == "Watertemperatuur"
    values = by_label(result)
    assert len(values) == 33
    assert {values[f"P{number}"]["value"] for number in DEFROST} == {0, 45, -5, 10, 12}
    assert values["P32"]["value"] == -5  # negatief, zoals in de opties
    assert adlar.get(p32) == 0x10000 - 5
    assert values["P110"]["value"] != 57
    assert (values["P110"]["unit"], values["P110"]["min"], values["P110"]["max"]) == ("°C", 30, 80)
    assert values["P30"]["meaning"].startswith("0 = slim")

    assert by_label(await overview(hass, entry, refresh=True))["P110"]["value"] == 57
    assert writes == []


async def test_overview_names_what_a_refresh_could_not_read(hass, entry, adlar, monkeypatch):
    del adlar.device.registers[P35]
    result = await overview(hass, entry, refresh=True)
    assert result["unread"] == ["P35"]
    assert by_label(result)["P36"]["value"] == 12

    asked: list[str] = []

    async def silent(actions, parameter):
        asked.append(parameter.label)
        raise RegisterActionError(500, "timeout") from TimeoutError("timeout")

    monkeypatch.setattr(p_reading, "read_p_parameter", silent)
    result = await overview(hass, entry, refresh=True)
    assert asked == ["P03", "P03", "P29", "P29"]  # na twee registers zonder antwoord stopt het lezen
    assert len(result["unread"]) == 33
    assert by_label(result)["P36"]["value"] == 12  # de laatst bekende waarde blijft staan

    async def gone(actions, parameter):
        raise RegisterActionError(503, "Niet verbonden") from ConnectionError("Niet verbonden")

    monkeypatch.setattr(p_reading, "read_p_parameter", gone)
    with pytest.raises(HomeAssistantError, match="Niet verbonden"):
        await overview(hass, entry, refresh=True)


async def test_overview_exists_only_for_aurora2(hass, adlar3):
    config_entry = await test_aurora3_integration.setup_aurora3(hass, adlar3)
    with pytest.raises(ServiceValidationError, match="bestaat niet bij Aurora III"):
        await overview(hass, config_entry)
