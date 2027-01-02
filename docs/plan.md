# Plan: de Homey-app Adlar Castra Warmtepomp als Home Assistant-integratie

## Doel

Een port van de Homey-app [Adlar Castra Warmtepomp](https://github.com/hhi/org.hhi.adlar-heatpump) (de hoofdrepo)
naar Home Assistant, met de opzet van de hoofdrepo. Wie de hoofdrepo kent, vindt hier dezelfde indeling,
dezelfde namen en dezelfde rekenlogica terug.

## Uitgangspunten (2026-12-12)

| Onderwerp | Besluit |
| --- | --- |
| Opzet | De eigen opzet van de hoofdrepo; de hoofdrepo is leidend. |
| Domein | `adlar_heatpump`, map `custom_components/adlar_heatpump`. Eén integratie voor alle drivers. |
| Drivers | Uiteindelijk alle drie (Modbus, Tuya, Aurora III). Eerst Modbus (`drivers/intelligent-heatpump-modbus`). |
| Services | Via een vertaallaag met dezelfde aanroepen als in Homey (zie *Vertaallaag*), zodat de services bijna regel voor regel geport worden. |
| Gidsrepo | [next_heatpump_homey](https://github.com/B0bWa/next_heatpump_homey) van B0bWa, een Home Assistant-integratie op basis van de Homey-app, laat zien wat in Home Assistant kan en mag. Gelezen is een eigen, niet-openbare voortzetting daarvan; "de gidsrepo" verderop in dit plan is die voortzetting. Ze is gids, geen bron: er wordt geen code uit overgenomen, behalve testhulpmiddelen en generatoren. |
| Niet mee | Nachtstand en fasebewaking (alleen in de gidsrepo, niet in de hoofdrepo). |
| Gebruikers | Geen; geen overzetstap of achterwaartse compatibiliteit nodig. |
| Basis | De Homey-app, versie 3.16.5, voor reparaties en generatoren. |

## Opzet van de map

Home Assistant verwacht de platformbestanden bovenin de map van de integratie. Daaronder volgt `lib/` de hoofdrepo
één op één, met Python-namen (`positional-pi-controller.ts` → `positional_pi_controller.py`).

```text
custom_components/adlar_heatpump/
  __init__.py, manifest.json, config_flow.py      Home Assistant-laag
  sensor.py, binary_sensor.py, entity.py          entiteiten uit de capabilities
  number.py, select.py, switch.py                 de instelbare capabilities (bediening)
  services.py                                     acties: de lees- en schrijfroutes van het Homey-expertdashboard
  own_settings.py                                 instellingen die de hoofdrepo niet heeft: startwaarden van de tellers
  own_flow_cards.py                               triggers en voorwaarden die niet uit HOOFDREPO_VERSIE komen: de olieretour
  p_parameters.py                                 de P-parameters op de installateurspagina (Aurora I/II via Modbus)
  homey/device.py                                 vertaallaag: de Homey-device-API, homey.__ en homey.flow
  homey/capabilities_data.py                      capability-definities (gegenereerd)
  lib/shared/…                                    = hoofdrepo lib/shared (rekenhulpen, tijd, adaptive)
  lib/modbus/constants_data.py                    = hoofdrepo lib/modbus/constants (gegenereerd)
  lib/modbus/protocol/…                           = hoofdrepo lib/modbus/protocol (registerdata gegenereerd)
  lib/modbus/services/…                           = hoofdrepo lib/modbus/services
  drivers/intelligent_heatpump_modbus/device.py   = hoofdrepo drivers/intelligent-heatpump-modbus/device.ts
  translations/                                   en, nl, de, fr (entiteitnamen gegenereerd)
tests/
  golden/                                         scenario's en uitkomsten van de TypeScript-bron
  test_hoofdrepo_units.py                         ports van de unit tests uit de hoofdrepo
  fake_adlar.py                                   een Aurora II als pymodbus-server op localhost
tools/                                            uitpakken van de hoofdrepo en de generatoren
```

### Werkwijze

- Functienamen in snake_case; datasleutels en veldnamen van momentopnamen blijven camelCase zoals in de
  hoofdrepo (`intervalMs`, `heatingSetpointC`), zodat een veld in beide repo's hetzelfde heet.
- JavaScript-rekenregels via `lib/shared/js_compat.py`: `Math.round` → `js_round`, `toFixed` → `js_to_fixed`.
- De hoofdrepo wordt niet aangeraakt: `sh tools/hoofdrepo.sh` pakt de versie uit `tools/HOOFDREPO_VERSIE` uit naar
  `build/hoofdrepo` (`git archive`).
- Testen: een venv met Python 3.14 en `requirements_test.txt` (de versies die Home Assistant 2026.10.4 vastzet, o.a.
  `pymodbus` 3.13.1), bijvoorbeeld `python3.14 -m venv .venv` en `.venv/bin/pip install -r requirements_test.txt`.
  Na `sh tools/hoofdrepo.sh` (de tests lezen `build/hoofdrepo`): `python -m pytest -q -p no:cacheprovider tests`.
  `python -m pyflakes custom_components tests tools` geeft alleen de twee bekende meldingen in
  `adlar_modbus_registers.py`.
- Gegenereerd, niet met de hand wijzigen:
  - registerdata: `node tools/dump_registers.ts > build/registers.json`, dan `python3 tools/generate_registers.py`;
  - capabilities en entiteitnamen: `python3 tools/generate_capabilities.py`;
  - constanten: `node --import ./tools/ts_register.mjs tools/dump_constants.ts > build/constants.json`, dan
    `python3 tools/generate_constants.py`;
  - teksten uit `locales/`: `python3 tools/generate_locales.py`;
  - golden tests: `python3 tools/golden_scenarios.py`, dan
    `node --import ./tools/ts_register.mjs tools/golden_hoofdrepo.ts` (na `npm install`; de laadhaken zetten de
    TypeScript van de hoofdrepo om, omdat Node zelf geen parameter properties kan strippen);
  - golden tests van COP en energie: `python3 tools/golden_cop_scenarios.py`, dan
    `node --import ./tools/ts_register.mjs tools/golden_cop.ts` (vaste klok in UTC).

## Vertaallaag

De services in de hoofdrepo gebruiken de Homey-API. De vertaallaag biedt dezelfde aanroepen met Home Assistant
eronder:

| Homey | Home Assistant |
| --- | --- |
| `setCapabilityValue` / `getCapabilityValue` | waarde in de device-facade (`homey/device.py`); de entiteit van die capability luistert mee |
| `addCapability` / `removeCapability` | entiteit erbij, of uit het entiteitenregister |
| capability-definities (`driver.compose.json`, `.homeycompose/capabilities`) | entiteiten: soort, eenheid, `device_class`, naam en vertalingen gegenereerd uit de definities |
| `getSetting` / `setSettings` (`driver.settings.compose.json`) | data (verbinding) en opties van de config entry, met de id's en standaardwaarden van de driver; instellingen die je vaak wijzigt later ook als `number`/`select`/`switch` |
| `getStoreValue` / `setStoreValue` | `Store` per koppeling |
| flowkaarten: acties | acties (`adlar_heatpump.…`) |
| `homey.flow.getDeviceTriggerCard` | apparaattrigger (`device_trigger.py`) met de velden van de kaart; elke automatisering is een flow met eigen velden, de run listener filtert per flow en de tokens staan in `trigger.tokens`. `getArgumentValues` geeft de velden van alle automatiseringen |
| `homey.flow.getConditionCard` | apparaatvoorwaarde (`device_condition.py`) met de velden van de kaart en de keuze "is / is niet" |
| `homey.flow.getActionCard` | actie `adlar_heatpump.<kaart zonder _modbus>`; rekenacties geven hun tokens als antwoord |
| `homey.__` | teksten uit `locales/` van de hoofdrepo in de taal van Home Assistant, anders Engels |
| `homey.setTimeout` / `setInterval` | timers op de event loop; bij unload allemaal gestopt |
| `homey.clock.getTimezone` | tijdzone van Home Assistant |
| `setAvailable` / `setUnavailable` / `setWarning` | beschikbaarheid van de entiteiten; waarschuwing in het log |
| Insights | recorder en statistieken van Home Assistant |

Instellingen: een gewijzigde optie gaat, zoals `onSettings` in Homey, zonder herstart naar de services; bij
gewijzigde verbindings- en pollinstellingen herstart het device de coördinator, zoals de hoofdrepo (de koppeling
wordt niet herladen). Een instelling komt mee met de fase waarin de service die haar
gebruikt wordt geport (de adaptieve regeling met fase 4, enzovoort). Fase 3 had geen nieuwe instelling nodig: de
instelling *COP-berekening aan/uit* zet de COP van de Modbus-driver niet uit; alleen de adaptieve regeling, de
gezondheidscheck en het prestatierapport lezen haar. Welke instellingen ook een entiteit worden, is open punt C.

## Fasering

Elke fase eindigt met werkende tests. Rekenlogica zonder Homey wordt vergeleken met de TypeScript-bron (gouden
tests); services krijgen een port van hun unit tests uit de hoofdrepo.

| Fase | Inhoud | Bron in de hoofdrepo |
| --- | --- | --- |
| 1 | Skelet: koppeling via Modbus, verbinding, registers, metingen als sensoren | `lib/modbus/protocol/*`, `modbus-connection-service`, `service-coordinator` (deels), `device.ts` |
| 2 | Bediening; registers en P/L-parameters lezen en schrijven zoals het expertdashboard | `device.ts` (capability-listeners), `dashboard-service` (de lees- en schrijfroutes), `parameter-descriptions`, `parameter-bank-texts` |
| 3 | COP en energie | `lib/shared/services/cop-calculator`, `rolling-cop-calculator`, `scop-calculator`, `energy-tracking-service`, `modbus-cop-service` |
| 4 | Adaptieve regeling, met de onderdelen die `adaptive-control-service` altijd maakt (besloten 2026-12-14) | `lib/shared/adaptive/*`, `adaptive-control-service`, `building-model-service`, `external-temperature-service`, `wind-correction-service`, `lib/modbus/adaptive/*` (`heating-controller`, `weighted-decision-maker`, `cop-optimizer`, `energy-price-optimizer`), `weather-forecast-service` |
| 5 | Inzichten | `building-insights-service` |
| 6 | Gezondheidscheck, prestatierapport, flowkaarten | `capability-health-service`, `performance-report-service`, `flow-card-manager-service`, `snapshot-trigger-service` |
| 7 | Tuya-driver | `drivers/intelligent-heat-pump`, `lib/tuya/*` |
| 8 | Aurora III-driver | `drivers/intelligent-heatpump-aurora3`, `lib/aurora3/*` |

## Fase 1 (klaar, 2026-12-12)

Besloten: pollen zoals de hoofdrepo (poll groups van `ModbusTcpService`, timers via de vertaallaag, entiteiten via
`applyModbusSnapshot`); alle capabilities nu, de instelbare voorlopig als sensor. Booleaanse capabilities worden
`binary_sensor`.

Geport: `adlar-modbus-registers` (data gegenereerd), `modbus-tcp-service` (op pymodbus), `adlar2-modbus-service`,
`parameter-bank-service`, `adlar-enum-mappers`, `modbus-connection-service`,
`service-coordinator` (verbinding, data, verbindingskwaliteit, ontdooiteller), `setpoint-range`,
`defrost-24h-counter`, `time-format` (deels) en uit `device.ts`: `onInit`, de capabilities en
`applyModbusSnapshot`. Entiteiten: 124 (117 uit `driver.compose.json` en 7 interne vermogenscapabilities).

Bewust anders dan Homey: de eerste verbinding start op de achtergrond (Home Assistant wacht er niet op);
`log_level` vervalt (Home Assistant regelt logging zelf); de info-instellingen vervallen.

Tests (116): golden tests van registerfuncties en momentopnamen tegen de TypeScript van de hoofdrepo, ports van
de unit tests (temperatuurschaal, statusbits, setpointbereik, ontdooiteller, parameterbanken), de TCP-service
en de Aurora II-service tegen een pymodbus-server op localhost, en de koppeling in Home Assistant.

## Fase 2 (klaar, 2026-12-13)

Besloten (2026-12-13):

- Instelbare capabilities per capability als bedienbare entiteit: getal → `number`, keuze → `select`, aan/uit →
  `switch`. Geen thermostaat-entiteit. De entity-ID's van deze tien gingen daarmee van `sensor.`/`binary_sensor.`
  naar `number.`/`select.`/`switch.`.
- Schrijven zoals Homey: een wijziging gaat meteen naar de pomp, met de grenzen van de capability-listeners in
  `device.ts`. Geen extra schrijfbeveiliging (die had alleen de gidsrepo).
- De P/L-parameters en de andere expertfuncties van het Homey-dashboard als acties met antwoord.

Geport: de capability-listeners uit `device.ts` (via `register_capability_listener` in de vertaallaag: eerst de
listener, lukt die dan krijgt de capability de waarde, anders gaat de fout naar de gebruiker); uit
`dashboard-service` de routes `/api/registers`, `/api/expert/read`, `/api/expert/write`, `/api/parameter-ranges`,
`/api/parameter-bank-block` en `/api/set-diy-curve` met `buildRegisterBlocks`; `parameter-descriptions` en
`parameter-bank-texts` met hun teksten uit `locales/` (gegenereerd: `python3 tools/generate_locales.py`).
Niet: `/api/write` van het interactieve dashboard (dat doen de entiteiten) en de opslag van doelwaarden voor de
adaptieve regeling (komt met fase 4).

De acties: `get_registers`, `read_register`, `write_register`, `get_parameter_ranges`, `read_parameter_ranges`,
`read_parameter_bank_block`, `set_diy_heating_curve`. Adressen mogen hexadecimaal (`0x0811`). Teksten volgen de
taal van Home Assistant, zoals het dashboard de taal van de browser volgde.

Tests (126): de registercatalogus is in drie talen en beide temperatuurschalen gelijk aan die van de hoofdrepo
(golden test via `tools/golden_hoofdrepo.ts`); entiteiten en acties schrijven naar een pymodbus-server op
localhost; de controles van de routes per foutgeval.

## Fase 3 (klaar, 2026-12-13)

Geport: `cop-calculator` (zeven methoden plus stilstand, uitschieters, diagnose), `rolling-cop-calculator`,
`scop-calculator` (EN 14825, één meting per UTC-uur), `modbus-cop-service`, `energy-tracking-service`,
`measured-power`, `cop-diagnostics`, `cop-method-display`, `power-threshold-monitor` en de constanten van de
Modbus-driver. In `device.ts` de COP-service (aanmaken, herstellen uit en bewaren in de store), de TTL van een uur
op externe stroming en buitentemperatuur en `triggerFlowCard`; in de coordinator de energiemeting (starten,
bijwerken per snapshot, verbinding weg en terug, opruimen).

Wat de gebruiker ziet: `adlar_cop` en `adlar_cop_method` per poll, dag-, week- en maand-COP met trend, SCOP met de
kwaliteitstekst, `measure_power` uit de interne of externe meting en `meter_power` als kWh-teller. De store houdt
`rolling_cop_data` (alleen de meetpunten), `scop_data` en de energietellers vast over een herstart. Optie
*Maximale geldige COP* (`cop_max_threshold`, 4–12, standaard 8): daarboven is een COP een uitschieter.

Wacht op een latere fase:

- kosten (`adlar_energy_cost_*`): de EnergyPriceOptimizer kwam met fase 4 en is sindsdien aangesloten;
- flowtriggers (vermogensdrempel, dagverbruik, mijlpalen, COP-trend): ze worden aangeroepen, maar doen pas iets
  in Home Assistant met fase 6 (open punt D). `registerPowerThresholdTrigger` staat in `app.ts` en komt dan mee;
- externe invoer (vermogen, stroming, buitentemperatuur) komt sinds fase 4 binnen via acties van de koppeling en
  wordt bij het opstarten hersteld door `_restoreExternalInputs`.

Tests (210): golden tests tegen de TypeScript voor 40 COP-gevallen (met tekst en diagnose), vier rolling-runs,
SCOP over twee maanden, de vermogenskeuze en de COP-service op de snapshotscenario's (ook met externe waarden);
ports van `cop-method-display.test.js`, `measured-energy-tracking.test.js` en `scop-hours.test.js`; COP, vermogen
en opslag in Home Assistant tegen de pymodbus-server.

Verschillen met JavaScript die de port nadoet: `x || standaard` met 0 als onwaar, Infinity en NaN bij delen door
nul, en een async functie die meteen tot de eerste wachtstap loopt (`spawn(..., eager=True)`): de energiemeting
leest per snapshot daardoor, net als in de hoofdrepo, de snapshot van de vorige poll.

## Fase 4 (klaar, 2026-12-14)

Geport: `lib/shared/adaptive/*` (gebouwmodel-learner, afgiftevertraging, modelgeschiedenis, vermogensgeschiedenis,
positionele PI-regelaar, stooklijnen, binnentemperatuur die niet meer verandert), `adaptive-control-service`,
`building-model-service`, `external-temperature-service`, `wind-correction-service`, `weather-forecast-service`
en `lib/modbus/adaptive/*` (`heating-controller`, `weighted-decision-maker`, `cop-optimizer`,
`energy-price-optimizer`). In de coördinator: de adaptieve regeling met haar resolvers (actief setpoint,
stooklijn van de pomp, DIY-stooklijn, pauze bij ontdooien), de prijsoptimalisatie voor de energiekosten, het
herstel van externe invoer bij het opstarten, `onSettings` en het opruimen. In `device.ts`: de opslag van
doelwaarden, de buitentemperatuur met terugval, `onSettings` en `validateSettings`.

Instellingen (open punt C): `tools/generate_settings.py` maakt uit `driver.settings.compose.json` 15 stappen met
67 instellingen in de opties, met de titels en hints van Homey als tekst (`settings_data.py`). *Adaptieve regeling
aan* (`switch.adlar_heatpump_adaptive_control_enabled`) en *Regelmodus*
(`select.adlar_heatpump_adaptive_control_mode`) zijn ook configuratie-entiteiten. De vertaallaag kreeg
`apply_settings`, `on_settings`, `validate_settings` en `SettingsError`; een afgewezen wijziging (bijv. een te
klein setpointbereik) geeft de foutmelding van de hoofdrepo en zet de opties terug. Niet overgenomen: de groepen
lokale dashboards en diagnose (`log_level`); de groep gebouwinzichten kwam met fase 5.

Acties (open punt D): `receive_external_power_data`, `receive_external_flow_data`,
`receive_external_ambient_data`, `receive_external_indoor_temperature`, `receive_external_energy_prices`,
`receive_external_wind_data`, `receive_external_solar_power`, `receive_external_solar_radiation` en
`set_desired_indoor_temperature`, met de controles van de flowkaarten (`external_data_actions.py`, de handlers van
`flow-card-manager-service`). Velden, grenzen en teksten komen uit de flowkaarten (`tools/generate_actions.py`).

Afwijking van de hoofdrepo: de migratie van de prijsdrempels uit 3.11.0 vervalt; elk device in de port begint
zoals een nieuw gekoppeld Homey-device, met automatische drempels. De luisteraar `energy:daily-reset` is niet
geport: in de hoofdrepo stuurt de Modbus-energiemeting die gebeurtenis nooit, en de service zet de dagteller zelf
terug.

Hersteld in de port: `tools/generate_locales.py` nam de secties `errors`, `building_model` en `adaptive_control`
niet mee, waardoor titels van het gebouwmodel en meldingen over de binnentemperatuur als sleutel zouden verschijnen.

Tests (537): ports van de unit tests van de hoofdrepo voor de gedeelde en Modbus-onderdelen (o.a.
`adaptive-control-service`, `building-model-learner` met karakterisering, `modbus-building-model-service`,
`emitter-delay`, `model-history`, `preheat-estimate`, `indoor-staleness`, `energy-price-*`, `wind-correction`,
`weighted-decision-maker`, `positional-pi-controller`, de instellingentests), de acties en de opties in Home
Assistant. Tests die de hoofdrepo alleen voor Tuya schrijft, zijn naar de Modbus-service vertaald (harde
bovengrens 60 °C in plaats van 65 °C); de Tuya- en Aurora III-delen volgen met fase 7 en 8.

## Fase 5 (klaar, 2026-12-14)

Geport: `building-insights-service` (`lib/modbus/services/building_insights_service.py`): de vier inzichten
(isolatie, voorverwarmen, warmteopslag, gebouwprofiel) op hun capabilities, de diagnose-JSON, de evaluatie elke
50 minuten, het voorverwarmadvies, de opslag `building_insights_state` en de publieke functies voor de flowkaarten
(`force_insight_analysis`, `is_insight_active`, `is_confidence_above`, `are_savings_above`). In de coördinator:
aanmaken, starten (niet kritiek), opnieuw evalueren na een ander gebouwprofiel, `onSettingsChanged` en opruimen.
De instellingengroep gebouwinzichten staat nu in de opties (16 stappen, 69 instellingen); de inzichten staan,
zoals in Homey, standaard uit. `js_json_stringify` kreeg inspringen (`JSON.stringify(x, null, 2)`).

De flowtriggers van de inzichten (`building_insight_detected`, `building_profile_mismatch`,
`pre_heat_recommendation`) worden aangeroepen, maar doen pas iets met fase 6, net als de actie
`force_insight_analysis` en de condities (open punt D). Sinds fase 6 werken ze.

Afwijkingen van de hoofdrepo: het nieuwe inzicht wordt met het vorige vergeleken,
zodat een verschuiving van 10 punten of meer in betrouwbaarheid de rustperiode van 12 uur doorbreekt; en aanzetten
in de instellingen start de evaluatie elke 50 minuten.

Tests (560): ports van `building-insights-lifecycle`, `-no-amounts`, `-preheat` en `-transient-blocking` (zonder het
deel over het prestatierapport; dat volgt in fase 6), tests van de twee afwijkingen, en een eenmalige vergelijking
van de vier detectoren met de TypeScript-bron over 12.800 combinaties van model, profiel, betrouwbaarheid,
blokkering, taal en prijzen (geen verschillen).

## Fase 6 (klaar, 2026-12-14)

Geport (`lib/modbus/services/`): `capability_health_service`, `performance_report_service` (met de teksten in vier
talen), `snapshot_trigger_service` en `flow_card_manager_service`; daarnaast `deprecated_card_notice`,
`seasonal_mode_calculator`, `curve_calculator` en `time_schedule_calculator` in `lib/shared`. De coördinator maakt
en start ze zoals de hoofdrepo: de gezondheidscheck vóór de energieboekhouding, het flowkaartbeheer daarna, en de
snapshottrigger na elke Modbus-snapshot.

Home Assistant (besluit D): `tools/generate_flow_cards.py` maakt uit `.homeycompose/flow` de kaartgegevens
(`flow_cards_data.py`), de vertalingen en het gegenereerde deel van `services.yaml`. `flows.py` zet de velden om
naar schema's en keuzevelden; `device_trigger.py` en `device_condition.py` koppelen de automatiseringen aan de
`FlowRegistry` van de koppeling (die bestaat al voordat de koppeling geladen is). De vertaallaag kreeg
`homey.flow` met trigger-, conditie- en actiekaarten.

Afwijkingen van de hoofdrepo: het dagelijkse rapport en de seizoensmodus in lokale
tijd; de COP-trendvoorwaarde met drie keuzes; de storingen zelf in het rapport; de drie COP-triggerkaarten filteren
op hun velden, en de dag- en maand-COP-kaarten worden ook in de Modbus-driver afgevuurd; de melding "capability niet
meer gezond" komt bij de tiende lege waarde. De overname van 3.16.2 voegt de ingestelde drempels voor dagverbruik,
dagkosten en eenmalige verbruiksmijlpalen toe.

Tests (612): ports van `modbus-snapshot-trigger-service`, `performance-report` (Modbus-deel),
`deprecated-card-notice` en de voorverwarmtests van `time-zone-schedule`; eigen tests van de run listeners,
instelacties, condities, rekenacties, het rapport om 23:00, de gezondheidscheck en de afwijkingen; en tests in Home
Assistant van apparaattriggers met tokens, voorwaarden met "is niet" en acties met antwoord.

## Fase 7 (klaar, 2026-12-17)

Bron: `drivers/intelligent-heat-pump` en `lib/tuya` (samen zo'n 24.000 regels). Unit tests in de hoofdrepo:
`dps-scale`, `tuya-connection-service.zombie`, `tuya-connection-settings`, `tuya-dashboard` en
`tuya-indoor-temperature-capabilities`.

Opzet:

- `lib/tuya/` naast `lib/modbus/`, één op één met de hoofdrepo. Wat in de hoofdrepo letterlijk gelijk is aan de
  Modbus-versie (`cop-optimizer`, `building-insights-service`, `wind-correction-service`), verwijst naar de
  Modbus-port; een test bewaakt dat die bestanden in de hoofdrepo gelijk blijven. De rest wordt een kopie met de
  eigen verschillen.
- De verbinding via `tinytuya` in één eigen thread (besluit G). Van de zombietest van de hoofdrepo gaan de delen over
  gedrag mee (incidentadministratie, meetbaarheid, publieke verbindingsstatus); F0-2 tot F0-4 testen omwegen om
  tuyapi heen en vervallen.
- `drivers/intelligent_heat_pump/device.py` = `drivers/intelligent-heat-pump/device.ts`; de DPS-mapping
  (`lib/tuya/definitions/adlar-mapping.ts`) wordt gegenereerd.
- Instelscherm: apparaat-ID, local key, IP-adres en protocolversie (3.3, 3.4, 3.5), zoals het koppelen in Homey.
- De dashboardroutes van Tuya worden acties, zoals bij Modbus (besloten 2026-12-14).

Voortgang:

- DPS-mapping en constanten: `tools/dump_tuya.ts` en `tools/generate_tuya.py` maken
  `lib/tuya/definitions/adlar_mapping_data.py` en `lib/tuya/constants_data.py`; `tools/hoofdrepo.sh` pakt ook het
  DP-model (`docs/Heatpump specs/DPsettings2one.csv`) uit, voor de port van `dps-scale` (`tests/test_tuya_mapping.py`).
- Verbindingsthread: `lib/tuya/tuya_link.py` (tinytuya ≥ 1.22, alleen openbare onderdelen). `tests/fake_tuya.py` is
  een warmtepomp met protocol 3.3 als TCP-server op localhost, met de berichtfuncties van tinytuya zelf;
  `tests/test_tuya_link.py` test verbinden, lezen, schrijven, meldingen, heartbeat, verbroken verbinding, een
  zwijgende warmtepomp en een verkeerde sleutel. Protocol 3.4 en 3.5 (sessiesleutel) zitten nog niet in het
  nep-apparaat.
- Verbindingsservice: `lib/tuya/services/tuya_connection_service.py`, met `lib/shared/error_types.py`. Het gedrag van de
  hoofdrepo (lagen 0–3, opnieuw verbinden met oplopende wachttijd en stroomonderbreker, publieke status,
  meldingen, dagteller, telemetrie); de omwegen om tuyapi heen vervallen (besluit G). De bewaking en het opnieuw
  verbinden schrijven niet naar de warmtepomp, en ze lopen ook door als de eerste verbinding na het starten mislukt
  (2027-01-02). `connection_status` staat nu
  in de gegenereerde teksten. `tests/test_tuya_connection_service.py`: de gedragsdelen van de zombietest van de
  hoofdrepo, en eigen tests tegen de nep-warmtepomp (verbinden, schrijven, verbroken verbinding en herstel met één
  verbinding tegelijk, zwijgende warmtepomp via laag 0, opnieuw verbinden, nieuwe inloggegevens, verkeerde sleutel,
  statustekst).
- Nagegaan, geen fout: laag 0, de heartbeatfout en de DNS-controle plannen een herstelpoging zonder de lopende timer
  op te ruimen. Een tweede keten stopt vanzelf: is de verbinding terug, dan plant `reconnectAutomatically` niets
  opnieuw in, en loopt er nog een poging, dan slaat ze zichzelf over. Ook op de verhouding uit de praktijk (20 s
  interval, 2 s pauze) bleef het bij één keten.
- Services van `lib/tuya` (2026-12-16): verwijzingen naar de Modbus-port voor `cop_optimizer`,
  `heating_controller`, `weighted_decision_maker`, `energy_price_optimizer`, `building_insights_service`,
  `wind_correction_service` en `scop_calculator` (die laatste met de Tuya-constanten; `SCOPCalculator` leest zijn
  constanten nu uit de klasse). Kopieën met de verschillen: `capability_health_service`, `energy_tracking_service`,
  `external_temperature_service`, `performance_report_service`, `building_model_service`,
  `adaptive_control_service` en `flow_card_manager_service` (de invoeracties via `TuyaExternalDataActions`, een
  subklasse van de Modbus-handlers). Alleen Tuya: `flow_helpers`, `indoor_temperature_capabilities` en
  `dashboard_device` (zonder de live-weergave, die in Home Assistant zelf zit). Drie fouten van de Homey-app gevonden
  en gemeld; de port volgt de hoofdrepo. Homey kent één device per driver.
- Servicecoördinator (2026-12-16): `lib/tuya/services/service_coordinator.py`, zonder `SettingsManagerService` en
  `HeatingCurveVisualizationService` (zoals bij Modbus).
- Tuya-device (2026-12-16): `drivers/intelligent_heat_pump/` met `device.py` (levensloop, migraties, optionele
  capabilities, bediening via de DPS, instellingen, verbindingsstatus, dagelijkse reset), `cop.py` (COP, SCOP,
  rolling COP, ontdooien in 24 uur, externe invoer) en `dps.py` (DPS naar capabilities, foutcodes, triggers voor
  modus, temperatuur en expertwaarden). `tools/generate_capabilities.py` schrijft ook de capability-tabel van de
  Tuya-driver (`drivers/intelligent_heat_pump/capabilities_data.py`, 106 capabilities: het manifest plus de drie
  diagnose-capabilities die het device zelf toevoegt). `tests/test_tuya_device.py`: verbinden, lezen, schrijven met
  afronding, ongeldige waarden, ontbrekende inloggegevens en optionele capabilities, tegen de nep-warmtepomp.
- `registerPowerThresholdTrigger` uit `app.ts` zit nu in beide devices (elk device heeft in de vertaallaag een eigen
  `homey.flow`). Daarbij bleek een gat in de vertaallaag: een kaart zond geen `update` uit als er een flow bij kwam
  of verdween, zodat de vermogensdrempel een later aangemaakte automatisering niet zag. Hersteld, met een test.
- `this.homey.log` en `this.homey.error` bestaan nu in de vertaallaag (de SCOP-calculator van Tuya gebruikt ze).
- Tests op `pymodbus` 3.13.1 (2026-12-17), de versie die Home Assistant 2026.10.4 vastzet; vastgelegd in
  `requirements_test.txt`. De datastore van pymodbus is in 3.13 een simulator geworden die registers als signed
  16 bits opslaat (waarden boven 32767 gaven een fout) en in 3.16 verdwijnt `setValues`. `tests/fake_adlar.py`
  houdt de registers daarom in een eigen opslag, met een servercontext die zowel 3.11 als 3.13 bedient.
- Een poll overleefde het uitladen van de koppeling (fout "Lingering task" in 2 tot 5 integratietests): pymodbus
  laat het antwoord van een lopend verzoek openstaan tot de timeout als de verbinding sluit, terwijl jsmodbus in de
  hoofdrepo het lopende verzoek bij elke 'close' van de socket afwijst ("connection to modbus server closed", zie
  `_closeSocket`). Sloot de unit de verbinding, dan maakte de service bij herverbinden een nieuwe sessie en bleef
  het verzoek van de oude hangen. `_Session` in `modbus_tcp_service.py` wijst zo'n verzoek nu af, zowel bij eigen
  sluiten als bij een verbroken verbinding, zonder extra socketfout (zoals jsmodbus). Met twee tests.
- Koppeling per driver in Home Assistant (2026-12-17). `driver_registry.py` bundelt per driver de
  capability-tabel, instellingen, configuratie-entiteiten, flowkaarten en de device-klasse; de entry-data heeft
  `driver` (ontbreekt: Modbus). Het koppelen begint met een keuzemenu (Modbus of Tuya); de Tuya-stap vraagt
  apparaat-ID, local key, IP-adres en protocolversie, zoals het koppelen in Homey, en zet die bij de eerste start
  in de store. De generatoren schrijven per driver: `tools/generate_settings.py` (Tuya: 19 groepen, 80 instellingen,
  met een eigen groep voor de verbinding), `tools/generate_flow_cards.py` (Tuya: 43 triggers, 29 voorwaarden,
  16 acties) en `tools/generate_capabilities.py` (9 Tuya-capabilities met een eigen `tuya_`-vertaalsleutel).
  Gedeelde acties nemen het ruimste bereik (`set_target_temperature` 5–75 °C) en de kaart van de driver
  controleert (Modbus 15–60 °C). De register-acties werken alleen voor Modbus.
- De flowkaarten die `app.ts` voor Tuya registreert: `drivers/intelligent_heat_pump/app_cards.py` (patroonkaarten,
  vermogens- en energiedrempels, vier samengestelde voorwaarden, 17 drempeltriggers, COP-triggers en de
  rekenacties). De zelfherstellende registratie is niet geport. Drie fouten van de Homey-app gevonden en gemeld;
  hersteld in 3.16.5 en zo overgenomen: 0 is een geldige waarde,
  `water_flow_rate_check` leest `flow_rate` en `cop_calculation_method_is` vergelijkt met de methode van de laatste
  COP-berekening (negen keuzes).
- De Tuya-dashboardroutes zijn acties: `tuya_get_capabilities`, `tuya_get_datapoints`, `tuya_get_changes`,
  `tuya_get_events`, `tuya_get_heating_curve`, `tuya_send_command` en `tuya_get_command`. De verbindingsstatus van
  het dashboard is nu de publieke status (`getPublicConnectionState`), zoals `snapshot()` in de hoofdrepo.
- Tests: `tests/test_tuya_integration.py` test koppelen, entiteiten, opties, acties en apparaatautomatiseringen per
  driver tegen de nep-warmtepomp. `tests/test_tuya_app_cards.py` test de kaarten uit `app.ts`.
- De overige unit tests van de hoofdrepo (2026-12-17):
  - `tests/test_tuya_connection_settings.py`: verbindingsinstellingen opslaan, tegen de nep-warmtepomp en een
    server die zwijgt of de verbinding sluit. Verschil door tinytuya: een gesloten verbinding vóór de
    onderhandeling geeft meteen een fout; TuyAPI wacht tot de deadline van de poging.
  - `tests/test_tuya_dashboard.py`: het geheugen van het dashboard. De HTTP-tests vervallen, want de routes zijn
    acties; het scheiden van meerdere devices vervalt ook (één device per driver).
  - `tests/test_tuya_indoor_temperature_capabilities.py`: zonder afwijkingen.
- Afgerond met 721 tests en een schone pyflakes. Niet gedekt: protocol 3.4 en 3.5 (sessiesleutel) in de
  nep-warmtepomp, en een test tegen een echte Tuya-warmtepomp vanuit Home Assistant.

Aanpak voor de rest (vastgelegd 2026-12-16):

- **Services van `lib/tuya`.** Gelijk aan Modbus (`cop-optimizer`, `building-insights-service`,
  `wind-correction-service`) of alleen anders in commentaar, typen of de vorm van een logregel (`heating-controller`,
  `weighted-decision-maker`, `energy-price-optimizer`, `scop-calculator`, `types/shared-interfaces`): verwijzen naar
  de Modbus-port. `tests/test_tuya_shared_sources.py` vergelijkt die bestanden in `build/hoofdrepo` (overgeslagen
  als die map ontbreekt): gelijke moeten gelijk blijven, de andere moeten hun vastgelegde inhoud houden. De rest is
  een kopie van de Modbus-port met de verschillen van de hoofdrepo: `capability-health-service`,
  `energy-tracking-service`, `external-temperature-service`, `performance-report-service`, `building-model-service`,
  `adaptive-control-service`, `flow-card-manager-service`, `service-coordinator`, plus wat alleen Tuya heeft
  (`flow-helpers`, `indoor-temperature-capabilities`, `dashboard-device`). Vervallen, zoals bij Modbus:
  `widget-state-service`, `dashboard-service` (de HTTP-server; de leesroutes worden acties),
  `heating-curve-visualization-service` (een Homey-afbeelding).
- **Tuya-device.** `drivers/intelligent_heat_pump/device.py`, met de methoden van `device.ts`. De terugval op een
  tweede, directe tuyapi-verbinding (`initializeFallbackTuyaDevice`, de fallback in `sendTuyaCommand` en
  `connectTuya`) vervalt onder besluit G: die opent een tweede verbinding naast die van de service, en de
  warmtepomp neemt er maar één tegelijk aan. Wat onSettings in Homey als melding teruggeeft, komt in het logboek.
- **Home Assistant per driver.** Een config entry krijgt `driver` in zijn data (ontbreekt: Modbus, zodat bestaande
  installaties blijven werken). Per driver een eigen capability-tabel, instellingen en flowkaarten, gegenereerd in
  `drivers/<driver>/`. Vertaalsleutels van Tuya krijgen `tuya_` ervoor als de tekst afwijkt van Modbus.
  Apparaattriggers en -voorwaarden tonen de kaarten van de driver van het apparaat. Acties met dezelfde naam in
  beide drivers delen één Home Assistant-actie; het schema neemt het ruimste bereik en daarna controleert de kaart
  van de driver van het apparaat. Het eerste scherm van de config flow vraagt de verbinding: Modbus of Tuya.

## Wat de gidsrepo leert over Home Assistant

- Een test-opzet met een nep-Modbus, zodat alles zonder warmtepomp getest kan worden.
- Gouden tests: generatoren in TypeScript die de bron van de hoofdrepo aanroepen, uitkomsten als JSON.
- Stabiele entity-ID's vanaf het begin; later wijzigen breekt dashboards en automatiseringen.
- Een registerkaart die uit de hoofdrepo gegenereerd wordt.

## Bijgewerkt naar 3.16.1 (2026-12-14)

De basis ging naar 3.16.1. Voor fase 1 tot en met 3 overgenomen:

- Storingen: `decodeFaults` leest de registers 0x0002–0x0009, `describeFault` geeft de omschrijving uit de
  bitnaam; `adlar-fault-descriptions` is vervallen. Dit deed de port al; de code is nu gelijk aan de hoofdrepo.
- COP-trend: `RollingCOPCalculator` bewaart alleen de meetpunten en negeert een opgeslagen `config`. Ook dit deed
  de port al.
- `modbus-cop-service`: de instelling `cop_max_threshold` (nieuwe optie).
- `modbus-tcp-service`: antwoorden met een verkeerd aantal registers of bytes, of een afwijkende schrijfecho,
  worden verworpen (gevolgd door een pauze van 1 s); een gepolde wijziging van een beschrijfbaar register, en de
  eerste lezing na een start, telt pas na een bevestigende tweede lezing; van 46 bewaakte instelregisters wordt
  de herkomst van een wijziging bepaald (eigen schrijfactie per route, aangepast door de pomp, extern, extern
  terwijl de app niet verbonden was), met de laatst geziene waarden in de store (`modbus_watched_registers`).
  Nieuw: `write-origin` (in Python een `ContextVar`) en `watched-registers`.
- `service-coordinator`: een verworpen antwoord als waarschuwing in het log; `device.ts`: herkomst
  *capability* bij de capability-listeners en *dashboard* bij de acties.
- Ports van `modbus-fault-decoding`, `rolling-cop-persistence`, `modbus-response-mismatch` (Aurora I/II),
  `modbus-confirmed-read` en `modbus-write-origin`. Tests: 261.

Zichtbaar wordt de herkomst en de teller van verworpen antwoorden in de hoofdrepo alleen in het dashboard. Die
routes zijn hier acties geworden (besloten 2026-12-14): `get_register_changelog` (wijzigingslog, modus *poll* of
*cache*), `get_register_cache` en `get_modbus_stats`, getest tegen de uitvoer van de hoofdrepo op dezelfde invoer.
In het wijzigingslog wijkt de port af bij negatieve waarden. Voor latere fasen:
windcorrectie en de herkomst *adaptive* (fase 4), herkomst *flow* en de flowkaarten (fase 6), binnentemperatuur
voor Tuya (fase 7), Aurora III-transport (fase 8).

## Fase 8 (klaar, 2026-12-18)

Bron: `drivers/intelligent-heatpump-aurora3` en `lib/aurora3` (samen zo'n 20.000 regels). Unit tests in de
hoofdrepo: `test/unit/aurora3/*` (`adaptive-control-service`, `adlar3-modbus-service`, `building-model-service`,
`dashboard-service`, `modbus-tcp-lifecycle`, `schema-renderer`, `service-coordinator`, `weighted-decision-maker`).
De registerwaarden van de simulator staan in `test/aurora3/test-sim3-registers-dump.txt`.

Opzet, zoals fase 7:

- `lib/aurora3/` naast `lib/modbus/` en `lib/tuya/`, één op één met de hoofdrepo. Gelijk aan de Modbus-versie
  (`building-insights-service`) of alleen anders in een import (`energy-tracking-service`): verwijzen naar de
  Modbus-port, bewaakt door een test op de bronnen in `build/hoofdrepo`. Kleine verschillen
  (`performance-report-service`: geen druk- en condensortemperaturen; `scop-calculator` en `cop-calculator`: geen
  methode `refrigerant_circuit`; `constants`) worden een kopie of een subklasse met die verschillen. De rest is een
  kopie van de Modbus-port met de verschillen van de hoofdrepo.
- Protocol: `adlar3-modbus-registers` (de registerkaart: input registers 0–109 via FC04, holding registers
  2100–2114 via FC03/06) wordt gegenereerd zoals de Aurora II-kaart; `adlar3-modbus-service` wordt geport.
  `modbus-tcp-service` van Aurora III is een oudere vorm van die van Modbus (geen bewaakte registers en herkomst,
  wel input registers): een kopie van de Modbus-port met die verschillen.
- `tests/fake_adlar3.py`: een Aurora III als pymodbus-server op localhost, met de registerwaarden van de simulator.
- Home Assistant: een derde driver `aurora3` in `driver_registry.py`, met eigen capability-tabel, instellingen en
  flowkaarten uit de generatoren, en een derde keuze in het koppelmenu. Het koppelscherm is dat van Modbus (host,
  poort, unit-id), zoals `pair/enter_modbus_info.html`.
- Vervallen, zoals bij Modbus en Tuya: `dashboard-service` (de leesroutes worden acties), `widget-state-service`.

Voortgang:

- Aanpak vastgelegd.
- Protocol klaar: registerkaart (gegenereerd, met functies), `modbus_tcp_service` als subklasse van de Modbus-port
  (FC04, polling per functiecode, eenvoudiger wijzigingslog zonder herkomst, `get_register_cache` geeft de cache
  zelf), `adlar3_modbus_service` en `modbus_runtime_service` (alleen `DeviceFeature`). Getest met de 17 tests van
  `adlar3-modbus-service.test.js` plus eigen tests, en tegen `tests/fake_adlar3.py` met de ruwe simulatorwaarden
  (`tests/golden/aurora3_sim3_registers.json`, zonder de kop van de dump).
- Constanten gegenereerd (`lib/aurora3/constants_data.py`; alleen `SCOP_METHOD_WEIGHTS` verschilt van Modbus).
- Services als verwijzing of subklasse, bewaakt door `tests/test_aurora3_shared_sources.py`: building-insights en
  energy-tracking (verwijzing), cop-calculator (lib/shared zonder `refrigerant_circuit`), scop-calculator,
  performance-report (geen druk- en condensortemperaturen), modbus-cop (COP uit wist de capabilities, databronnen
  van Aurora III), building-model (modus `adlar_mode_aurora3`, tapwaterpoort), capability-health en
  modbus-connection (`set_feature`, FC04, geen parameterbanken). De Modbus-port kreeg daarvoor klasse-attributen
  per driver, zonder gedragswijziging.
- Adaptieve regeling als subklasse (gebouwmodel van Aurora III, geen vaste en DIY-stooklijnen, logregel 4-2107).
  Snapshot-trigger en flowkaartmanager als kopie, zoals in de hoofdrepo: kaarten met `_aurora3`, de 12 drempeltriggers,
  stille modus, tapwaterfunctie en bijverwarming als actie en voorwaarde, een strikte drempel (Modbus: ook gelijk).
  De COP-triggerfilters en energiedrempels, in Homey app-breed, staan zoals bij Modbus per apparaat. Service-coördinator
  als subklasse: services van Aurora III, medium-momentopname zonder invloed op de pollgezondheid, setpoint 4-2107,
  Reg 67 als stooklijn van de warmtepomp, pauze bij ontdooien en tapwater. Getest met de coördinatortests en de
  adaptieve tests van `test/unit/aurora3` (de gedeelde gevallen draaien met de Aurora III-service).
- Homey-fout gevonden: de stooklijn van de warmtepomp blijft eeuwig "nog niet gelezen", omdat de slow-groep geen
  momentopname geeft. De port noteert het lezen bij `poll-group-succeeded`.
- Generatoren: capabilities, instellingen en flowkaarten van Aurora III in `drivers/intelligent_heatpump_aurora3/`.
  Vertaalsleutels met `aurora3_` waar de tekst afwijkt van Modbus (tien temperatuursensoren met de sensornamen van
  Aurora III); de stappen van de opties altijd met `aurora3_` (zelfde groeps-id's als Modbus, andere instellingen:
  `modbus_timeout_s`, de groep `experimental`, geen `cop_max_threshold` en `adaptive_curve_fixed`). Acties zonder
  `_aurora3` als de velden gelijk zijn aan die van een andere driver, anders met de kaart-id van de hoofdrepo
  (`set_heating_mode_aurora3`: andere modi dan Modbus). Nieuw: `set_silent_mode`, `set_dhw_function`,
  `set_backup_heater`.
- Derde driver `aurora3` in `driver_registry.py` en in het koppelmenu, met het koppelscherm van Modbus en hetzelfde
  id als in Homey (`modbus-<host>-<unit>`, dus één warmtepomp per adres). De invoeracties gebruiken de handlers van
  Modbus.
- Device als subklasse van het Modbus-device (dat kreeg klasse-attributen per driver, zonder gedragswijziging):
  services van Aurora III met `timeoutMs`, aan/uit alleen met `experimental_zone_onoff`, tapwater, stille modus
  (niveau 2 alleen bij R290) en bijverwarming via `set_feature`, de momentopname naar de capabilities, de waarschuwing
  bij registers 74/75 op 0. Getest tegen `tests/fake_adlar3.py` (`tests/test_aurora3_integration.py`).
- Registeracties (`lib/aurora3/services/register_actions.py`): de lees- en schrijfroutes van
  `lib/aurora3/services/dashboard-service.ts` als dezelfde acties als bij Modbus. `read_register` kreeg het veld
  `is_input` voor de input registers (FC04); Aurora I/II weigert dat. Zoals in de hoofdrepo: twee registerblokken
  met Engelse namen, schrijven controleert alleen adres en waarde, geen parameterbanken en DIY-stooklijn (die acties
  weigeren bij Aurora III).
- Tests van `test/unit/aurora3`: `dashboard-service` voor zover het dashboard bestaat
  (`tests/test_aurora3_register_actions.py`), `building-model-service` (`tests/test_aurora3_building_model_service.py`,
  de gedeelde gevallen met de Aurora III-service) en `weighted-decision-maker` (dezelfde test op de Modbus-beslisser,
  al in `tests/test_wind_and_decisions.py`). `schema-renderer` vervalt: die test de pagina van het processchema.

## Uitrolklaar (2026-12-18)

- `README.md`, `hacs.json` (minimaal Home Assistant 2026.2) en een gesorteerd manifest (`domain`, `name`, dan
  alfabetisch, zoals `hassfest` eist), met `tinytuya` bij de loggers.
- Pictogram in `custom_components/adlar_heatpump/brand/` (vanaf Home Assistant 2026.3): het gele Adlar-logo uit de
  hoofdrepo (`assets/adlar-icon-yellow.svg`), 256 en 512 pixels.
- `.github/workflows/tests.yaml`: tests en pyflakes op Python 3.14 met `requirements_test.txt`. Zonder
  `build/hoofdrepo` slaan de bronbewaking en de taaltest over.
- `.github/workflows/validate.yaml`: `hassfest`, en de HACS-controle zodra de repository openbaar is.
- `hassfest` van Home Assistant Core 2026.10.4 lokaal gedraaid (alleen `script/`, met een stand-in voor het pakket
  `infrared_protocols` en voor `ruff`): geen fouten meer na drie aanpassingen in de generatoren. Keuzesleutels van
  acties in kleine letters (`H1` wordt `h1`; `flows.option_key`); de acties nemen ook het id van Homey aan en geven
  dat door. Het JSON-voorbeeld van `receive_external_energy_prices` is de placeholder `{prices_object}`
  (`services.DESCRIPTION_PLACEHOLDERS`), want accolades in een vertaling zijn een placeholder. Spaties aan begin en
  eind van teksten uit de hoofdrepo vallen weg. `tests/test_translations_rules.py` legt die regels vast voor alle
  vier de talen (`hassfest` controleert alleen `en.json`).
- Nog niet gedaan: een test op een echte warmtepomp. Voorbereid in `docs/testplan-echte-warmtepomp.md`: eerst
  alleen lezen, dan één bediening tegelijk, dan rekenwerk en regeling. `tests/test_no_writes_by_default.py` toont
  dat de integratie met de standaardinstellingen niets schrijft (alle drie de drivers, echte poll-rondes; de tijd
  vooruitzetten kan niet, want dan valt de verbinding weg). Tijdens de test moet Homey van de warmtepomp af: Tuya
  neemt één verbinding tegelijk aan.
- Eerste test op een echte Tuya-warmtepomp (2026-12-18, Home Assistant 2026.12.0): koppelen gelukt, verbinding
  staat, temperaturen kloppen. 58 entiteiten, precies die van de nep-warmtepomp met standaardinstellingen (de
  Tuya-driver voegt de rest toe als functies aangaan). Gevonden: capability-waarden stonden alleen in het geheugen,
  terwijl Homey ze over een herstart bewaart. Na een herstart was onder meer `target_temperature.indoor` leeg, zodat
  de adaptieve regeling elke cyclus oversloeg. Nu bewaard in een eigen Store per config entry
  (`adlar_heatpump.<entry_id>.values`), hooguit eens per minuut weggeschreven en direct bij unload;
  `tests/test_capability_values_persist.py`. Na de herstart verscheen het bestand binnen een minuut, voor elke koppeling. Daarin viel op: de COP-trend toonde `trend_descriptions.moderate_decline`,
  de kale sleutel. `tools/generate_locales.py` nam maar negen secties uit de locales over, terwijl Homey's `__`
  het hele bestand ziet (ook `scop_status` en `COP calculation disabled` ontbraken). Nu gaan alle secties mee;
  `tests/test_translation_keys.py` zoekt elke vertaalsleutel in de code en controleert hem in alle vier de talen.
  Met twee koppelingen naast elkaar kreeg de tweede `_2` achter elke entiteit, omdat de
  entity-ID's geen apparaat bevatten. Nu `<platform>.adlar_heatpump_<driver>_<capability>` (besluit B), met een
  eenmalige hernoeming bij het opstarten; een zelfgekozen naam blijft staan (`tests/test_entity_naming.py`). De
  titel van een Modbus-koppeling houdt het adres, zoals de apparaatnaam in Homey (`driver.ts`, list_devices).
  Fase 3 van het testplan begint nu met wat de warmtepomp niet raakt; het setpoint is optioneel.
  Fase 3: de bedrijfsmodus (Tuya) op boost gezet; de wijziging kwam aan en de verbinding bleef staan. Bij het
  nalopen van het optiescherm bleek dat de groepen gebouwmodel en prijsoptimalisatie (alle drie de drivers) al bij
  het openen crashten: Homey gebruikt stappen van 0,0005 en 0,0001, Home Assistant weigert in een getalveld een stap
  onder 0,001. Zo'n stap wordt nu "any" (min en max blijven); `tests/test_options_groups.py` bouwt elk veld van
  elke driver en opent en bewaart elke Tuya-groep zoals de frontend.
  Een functie die uit en weer aan ging, bracht entiteiten zonder driver in de naam terug: Home Assistant onthoudt de
  entity-ID van een verwijderde entiteit. Nu krijgt een terugkerende entiteit meteen de naam met driver; een
  zelfgekozen naam blijft (`tests/test_entity_naming.py`).

## Bijgewerkt naar 3.16.2 (2026-12-16)

Basis 3.16.2, uitgepakt in `build/hoofdrepo`; generatoren en gouden tests
draaien daarop. 3.16.2 herstelt alle gemelde fouten die nog open waren. Wat de port bij
fase 4–6 als afwijking deed, is daarmee het gedrag van de hoofdrepo; de labels "afwijking" zijn uit code en tests.
Nieuw overgenomen: drempels per automatisering voor dagverbruik, dagkosten en de eenmalige verbruiksmijlpaal
(`lib/shared/energy_flow_thresholds.py`), de COP-trendvoorwaarde met trendkeuze en "is / is niet", de registerfactor
in het wijzigingslog, en het vervallen van de instelling `daily_cost_threshold`. De beschrijvingen bij fase 4–6
hierboven geven de stand van toen.

## Bijgewerkt naar 3.16.4 (2026-12-17)

Basis 3.16.4. Alleen het Tuya-device veranderde: het bewaart rolling COP en
SCOP nu ook zonder verwijderen (de vierde gemelde Tuya-fout). Overgenomen in
`drivers/intelligent_heat_pump/cop.py` en `device.py`: elk geldig rolling-COP-punt wordt direct en op volgorde
opgeslagen voordat de COP verschijnt; SCOP-uurmetingen gaan gebundeld na één minuut; een mislukte schrijfactie wordt
opnieuw gepland; `on_uninit` en `on_deleted` delen één afsluitroutine die eerst de openstaande gegevens wegschrijft.
`tests/test_tuya_cop_persistence.py` is de port van `test/unit/tuya-cop-persistence.test.js`. De generatoren gaven
alleen een nieuwe bronregel.

In Home Assistant bundelt de store schrijfacties en zet ze binnen 5 seconden op schijf; bij een gewone stop of
herstart schrijft Home Assistant openstaande wijzigingen eerst weg. Alleen een harde onderbreking binnen die
5 seconden kan het laatste punt kosten.

## Niet geport

- Homey-specifiek: widgets, `widget-state-service`, `self-healing-registry`, `flow-handler-wrapper`,
  `settings-manager-service`, de pagina's van het dashboard van de app. Van `dashboard-service` zijn de lees- en
  schrijfroutes acties geworden (fase 2), net als wijzigingslog, registercache en `/api/modbus-stats` (bij de
  bijwerking naar 3.16.1); de rest (snapshot, capabilities, live-weergave) staat in Home Assistant zelf. Een eigen Home Assistant-dashboard of kaart kan later dezelfde acties gebruiken.
- Nachtstand en fasebewaking.

## Open punten

Beslissingen die nodig zijn voor of tijdens een fase, met een letter genummerd.

| # | Punt | Status |
| --- | --- | --- |
| A | Weergavenaam in Home Assistant | ✅ *Adlar Castra Heatpump* (Nederlands via vertalingen). Apparaatnaam per driver, bijv. *Aurora I/II via Modbus* |
| B | Entity-ID's | ✅ capability één op één, met de driver als apparaat: `<platform>.adlar_heatpump_<driver>_<capability>`, punt wordt underscore (`measure_temperature.outlet` → `sensor.adlar_heatpump_modbus_measure_temperature_outlet`); unique_id = entry-ID + capability-ID. Oude namen zonder driver worden bij het opstarten hernoemd (2026-12-18) |
| C | Welke instellingen ook entiteit worden | ✅ (2026-12-14) Alle instellingen in de opties, in stappen per Homey-groep. *Adaptieve regeling aan* (schakelaar) en *Regelmodus* (keuzelijst) zijn daarnaast een configuratie-entiteit. Een gewijzigde instelling gaat, zoals `onSettings` in Homey, zonder herstart naar de services; alleen verbinding en pollen herstarten de coördinator |
| D | Flowkaarten: welke als actie, trigger of conditie | ✅ (2026-12-14) De invoeracties `receive_external_*` en `set_desired_indoor_temperature` werden in fase 4 acties. In fase 6: alle 42 triggers apparaattrigger (velden, tokens en filter per automatisering zoals in Homey), alle 24 condities apparaatvoorwaarde met "is / is niet", de 16 overige acties actie van de koppeling (9 instelacties met de controles van Homey, 7 reken- en rapportacties die hun tokens teruggeven). Het prestatierapport toont de storingen zelf in plaats van hun aantal |
| E | Python-versie en minimale Home Assistant-versie | ✅ zoals de gidsrepo: Home Assistant 2026.2, Python 3.13. pymodbus: Home Assistant 2026.2 zet zelf 3.11.2 vast, dus `pymodbus>=3.11.2` in het manifest (de gebruikte API is gelijk aan 3.16). De tests draaien sinds 2026-12-17 tegen Home Assistant 2026.10.4 met pymodbus 3.13.1 (`requirements_test.txt`); de nep-Modbus werkt ook met 3.11.2 |
| F | Licentie | ✅ GPL-3.0, zoals de hoofdrepo (`LICENSE`) |
| G | Tuya-protocol in plaats van tuyapi | ✅ (2026-12-16) `tinytuya` (pip, zoals de gidsrepo). Eén thread bezit de vaste verbinding: hij leest met `receive()`, stuurt zelf de heartbeat en voert commando's uit een wachtrij uit, zodat er nooit twee aanvragen tegelijk lopen. Geport wordt het gedrag van de verbindingsservice, niet de omwegen om tuyapi heen: geen diepe socket-foutafhandeling (een fout in de thread kan Home Assistant niet laten crashen), geen aanvraagslot, geen hergebruik van een verbindingsobject en geen toegang tot de interne socket. Wel: laag 0 (bewaakt nu de antwoorden op de heartbeats van de thread), zombiedetectie (verbinding open, geen antwoord), maar één verbinding tegelijk naar de warmtepomp, opnieuw verbinden met oplopende wachttijd tot 30 minuten, de wekpoging na lange uitval, TCP-keepalive, de publieke verbindingsstatus pas bij aanhoudende uitval, en de tellers en telemetrie als capability |

## Bijgewerkt naar 3.16.5 (2026-12-17)

Basis 3.16.5. Alleen `app.ts` en de kaart `cop_calculation_method_is` veranderden: de drie
Tuya-fouten uit fase 7 zijn hersteld en zo overgenomen in `drivers/intelligent_heat_pump/app_cards.py`. De zes
triggers en `water_flow_rate_check` controleren op eindige getallen; `cop_calculation_method_is` vergelijkt met de
methode van de laatste COP-berekening (`get_cop_diagnostic` in `cop.py`, de port van `getCOPDiagnostic`) en heeft
negen keuzes. De port van de drie nieuwe tests uit `test/unit/cop-flow-cards.test.js` staat in
`tests/test_tuya_app_cards.py`. De generatoren gaven verder alleen een nieuwe bronregel.

## Compressorstatus via Tuya (2026-12-20)

Afwijking van de hoofdrepo, gevonden in fase 4 van het testplan op een echte warmtepomp: DPS 27 (`compressor_state`)
was `true` terwijl de compressor stilstond, en werd nooit `false`. Daardoor leerde het gebouwmodel niet bij stilstand
en gaf de voorwaarde *compressor draait* altijd "ja". `adlar_state_compressor_state` volgt nu de frequentie (DPS 20,
boven 0 is aan), zoals in de Modbus-driver; DPS 27 telt alleen zolang er geen frequentie is
(`drivers/intelligent_heat_pump/dps.py`). Gevolg: na meer dan een uur stilstand krijgt de rolling COP een meetpunt met
COP 0, zoals de code bedoelt, zodat de dag-COP lager kan uitvallen (vervallen op 2026-12-23, zie *Gemiddelde COP*).
Drie tests in `tests/test_tuya_device.py`.

## PI-geschiedenis over een herstart heen (2026-12-20)

Afwijking van de hoofdrepo 3.16.5, gevonden bij het testen van een herstart: de klassieke PI-regeling middelt de
laatste 24 fouten buiten de dode zone (2 uur regelrondes), maar die lijst werd alleen opgeslagen bij het uitzetten van
de adaptieve regeling. Na een herstart begon hij leeg, of kwam een lijst van vóór zo'n pauze terug, hoe oud ook; die
kon het advies omkeren (nagespeeld: van −2,6 °C naar +0,85 °C bij een te warme kamer). De lijst wordt nu na elke
klassieke regelronde opgeslagen als `{errors, savedAt}` en bij het starten alleen teruggezet als hij hoogstens 24
regelrondes oud is; een kale lijst zonder tijdstip niet. Uitzetten maakt de lijst leeg
(`lib/{tuya,modbus}/services/adaptive_control_service.py`, Aurora III erft van Modbus). Twaalf tests in
`tests/test_pi_history_persistence.py`.

## Gemiddelde COP (2026-12-23)

Overgenomen uit hoofdrepo 3.17.0, los van de vaste basis 3.16.5: `tools/gemiddelde-cop.patch` zet de drie gewijzigde
bestanden in `build/hoofdrepo` en vervalt als `HOOFDREPO_VERSIE` op v3.17.0 of nieuwer staat.

De dag-, week- en maand-COP waren een gemiddelde van losse COP-waarden, met COP 0 bij stilstand en hooguit 48 uur aan
meetpunten. Nu is het de totale warmte gedeeld door de totale stroom (`lib/shared/services/rolling_cop_calculator.py`):

- elke meting telt voor de tijd tot de volgende, hooguit een minuut (of twee keer een langer ingesteld interval);
- ontdooien telt mee; stilstand, koelen, meetfouten en een verbroken verbinding niet;
- gemeten waarden gaan voor; schattingen gelden als minder dan de helft van de draaitijd gemeten is;
- de dag-COP verschijnt na een halfuur draaien, de week-COP na 3 dagen en de maand-COP na 14 dagen. Tot die tijd en na
  een periode zonder draaien is de sensor *onbekend*.

De store houdt totalen per klokuur over 30 dagen (`rolling_cop_data`, versie 2) en wordt elke vijf minuten bijgewerkt.
Meetpunten van oudere versies vervallen: het gemiddelde begint na de update opnieuw. De golden test vergelijkt een
gesimuleerde periode van ruim een maand en 75 losse berekeningen met de TypeScript.

## Prijzen per kwartier en all-in prijzen (2026-12-25)

Overgenomen uit hoofdrepo 3.17.0, los van de vaste basis 3.16.5: `tools/prijsinvoer.patch` zet de gewijzigde bestanden
in `build/hoofdrepo` en vervalt als `HOOFDREPO_VERSIE` op v3.17.0 of nieuwer staat.

Twee instellingen zeggen wat de gebruiker aanlevert: `price_input_interval` (`hour` of `quarter`) en `price_input_type`
(`market` of `all_in`). `lib/shared/adaptive/external_price_input.py` zet de prijzen bij ontvangst om naar kale
marktprijzen per uur; de rest van de prijsoptimalisatie en de opgeslagen prijzen veranderen niet. Met de
standaardwaarden gaan de prijzen ongewijzigd door.

`lib/shared/adaptive/external_price_count_notice.py` meldt een aantal prijzen dat niet bij `price_input_interval` past:
bij `hour` meer dan 50, bij `quarter` een aantal dat niet deelbaar is door 4. Het aantal is een aanwijzing, geen bewijs,
dus de prijzen worden wel gebruikt.

## Warmteteller, gemiddelde COP en prijsgrens (2026-12-28)

Overgenomen uit hoofdrepo 3.19.0, los van de vaste basis 3.16.5: `tools/warmte-en-gemiddelde.patch` zet de gewijzigde
bestanden in `build/hoofdrepo` en vervalt als `HOOFDREPO_VERSIE` op v3.19.0 of nieuwer staat.

- De geleverde warmte telt rechtstreeks uit het debiet en ΔT (`lib/shared/services/water_heat.py`), ook zonder
  stroommeting en met de COP-berekening uit.
- Het oudste klokuur telt in de gemiddelde COP voor het deel dat nog in de periode valt.
- De triggers voor een gewijzigde dag- of maand-COP vergelijken met de waarde waarbij ze de vorige keer afgingen, zodat
  ook een langzame verandering van 0,2 telt.
- De grens van −1 tot 5 €/kWh geldt per kwartier voor de kale prijs, net als bij een prijs per uur.
- De warmteafgifte is 0 als het water kouder terugkomt in een stand die niet kan koelen.
- Tuya: een debiet dat via een actie binnenkomt, vervalt na een uur, zoals bij Modbus.

## Afgiftevertraging (2026-12-28)

`tools/afgiftevertraging.patch` zet dezelfde wijziging als in de hoofdrepo in `build/hoofdrepo` en vervalt als
`HOOFDREPO_VERSIE` op een versie staat die haar bevat.

- Een startwaarde die even goed past als de beste kandidaat, blijft staan. 0 minuten wordt nooit gekozen.
- Een andere startwaarde wordt meteen beoordeeld met de uren die er al zijn.
- Het gebouwmodel resetten wist ook de geleerde vertraging en haar uren.

## Gebouwinzichten (2026-12-29)

`tools/gebouwinzichten.patch` zet dezelfde wijziging als in de hoofdrepo in `build/hoofdrepo` en vervalt als
`HOOFDREPO_VERSIE` op een versie staat die haar bevat.

- `insight` en `recommendation` hebben elk een eigen tekst (`lib/shared/adaptive/building_insight_texts.py`).
- De aanbeveling bij voorverwarmen herhaalt het aantal uren niet; dat staat al in `insight` (2027-01-01).
- Duurt 2 °C opwarmen bij het huidige weer langer dan 48 uur, dan staat dat ook in `insight`.

## SCOP per uur en de warmteteller van Tuya (2026-12-29)

`tools/scop-per-uur.patch` zet dezelfde wijziging als in de hoofdrepo in `build/hoofdrepo` en vervalt als
`HOOFDREPO_VERSIE` op een versie staat die haar bevat.

- SCOP gebruikte de eerste COP van elk uur, na een stilstand die van vlak na de start. Nu telt de gemiddelde COP over
  het uur, gewogen naar draaitijd. Uren waarvan het gemiddelde nog bekend is (30 dagen), worden gecorrigeerd.
- Tuya: een korte onderbreking van de verbinding kost geen geleverde warmte meer; de volgende meting vult hooguit een
  minuut aan.

## Berekende waarden (2026-12-29)

`tools/berekende-waarden.patch` zet dezelfde wijzigingen als in de hoofdrepo in `build/hoofdrepo` en vervalt als
`HOOFDREPO_VERSIE` op een versie staat die haar bevat. De uitleg staat daar in ADR-072.

- COP-optimizer: leert van hele compressorruns, op de ingestelde temperatuur, en beoordeelt de laatste hele run. Hij
  adviseert hooguit één stap lager per run en nooit een hogere temperatuur.
- "Prijsvoordeel vandaag" vervangt het besparingspotentieel: de gemiddelde prijs van vandaag min die
  van het goedkoopste blok, in €/kWh. De sensor blijft 0 zolang minder dan driekwart van de uren bekend is.
- Gebouwmodel: toont de mediaan over 7 dagen; leren en regelen gebruiken de leerder zelf en de voorverwarmtijd het
  gemiddelde van een dag.
- Zonnestraling: begrensd tot wat bij heldere hemel kan.
- Voorverwarminzicht: alleen de berekende tijd, bij vol vermogen. Prestatierapport: geen actuele COP bij stilstand.
- De uurkosten heten "Energiekosten dit uur", in € in plaats van €/h. Home Assistant meldt de andere eenheid van beide
  sensoren eenmalig bij de statistieken (Ontwikkelaarstools); tot de gebruiker daar kiest, komt er geen
  langetermijnstatistiek bij.

## Modbus-verzoeken zonder antwoord (2026-12-29)

`lib/modbus/protocol/timeout_watch.py` bestaat alleen hier; de Modbus-bibliotheek van de hoofdrepo logt dit niet.

- pymodbus logt bij elk gemist antwoord een fout met de laatste berichten van alle Modbus-verbindingen in Home
  Assistant. Voor eigen verzoeken vervalt die regel, behalve met debug aan. Regels van andere integraties blijven.
- Na 10 gemiste antwoorden in een kwartier volgt één waarschuwing met de registers die zonder antwoord bleven.

## Waterregeling (2026-12-31)

De keuzelijst *Waterregeling* (`adlar_water_control`, alleen Aurora I/II via Modbus) leest en schrijft P116. Ze staat in
`OWN_AURORA2_CAPABILITIES`, want de hoofdrepo heeft deze capability niet. Het uitlopen van de adaptieve regeling rekent nog
altijd met de aanvoer, ook bij regeling op de inlaat; dat is een besluit voor alle platformen samen.
