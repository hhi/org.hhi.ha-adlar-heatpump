# Adlar Castra Heatpump voor Home Assistant

Lokaal uitlezen en regelen van Adlar Castra-warmtepompen (Aurora I, II en III) in Home Assistant: een port van de
Homey-app [Adlar Castra Warmtepomp](https://github.com/hhi/org.hhi.adlar-heatpump), met dezelfde indeling, namen en
rekenlogica.

[Installeren](#installeren) · [Wat de integratie biedt](#wat-de-integratie-biedt) · [Instellingen](#instellingen) ·
[Automatiseringen](#automatiseringen) · [Acties](#acties) · [Documentatie](#documentatie) · [Hulp](#hulp) ·
[Credits](#credits)

> **Status: in gebruik op echte warmtepompen**, via alle drie de verbindingen. Nog niet op een echte warmtepomp bevestigd
> zijn de gemiddelde COP per maand, het tellen van ontdooiingen bij de Aurora III en het opnieuw verbinden via Tuya na
> een lange storing. Daarnaast draaien ruim 1600 tests tegen nagebootste warmtepompen en gouden tests tegen de
> TypeScript van de Homey-app. Meld wat je tegenkomt.

Kies bij het koppelen de verbinding die bij je warmtepomp past:

| Keuze | Warmtepomp | Verbinding |
| --- | --- | --- |
| **Aurora I/II via Modbus** | Aurora I en II | RS485 via een Modbus TCP-gateway, zoals de Elfin EW11A |
| **Aurora III via Modbus** | Aurora III | RS485 via een Modbus TCP-gateway |
| **Aurora I/II via Tuya** | Aurora I en II | Tuya Local API over het eigen netwerk (Device ID en Local Key nodig) |

Alle verbindingen werken lokaal, zonder cloud.

## Vereisten

- Home Assistant 2026.2 of nieuwer (het eigen pictogram verschijnt vanaf 2026.3, installeren via de marketplace kan
  vanaf 2026.11)
- De warmtepomp of de gateway in hetzelfde netwerk, met een vast IP-adres
- Voor Modbus: een bedrade RS485-verbinding en een bereikbare Modbus TCP-gateway
- Voor Tuya: IP-adres, Device ID, Local Key en protocolversie (3.3, 3.4 of 3.5)

## Installeren

### Via de marketplace (aanbevolen)

1. Open [deze repository in de marketplace](https://my.home-assistant.io/redirect/marketplace_repository/?owner=hhi&repository=org.hhi.ha-adlar-heatpump&category=integration)
   van je Home Assistant. De eerste keer vraagt de marketplace om een koppeling met GitHub; die keur je goed op
   GitHub, zonder wachtwoord in Home Assistant. Of voeg de repository zelf toe in de marketplace:
   `https://github.com/hhi/org.hhi.ha-adlar-heatpump`, type *Integratie*.
2. Installeer *Adlar Castra Heatpump* en herstart Home Assistant. Updates verschijnen daarna vanzelf in de
   marketplace.

<!-- ha-marketplace:exclude-start -->
### Handmatig

Kopieer de map `custom_components/adlar_heatpump` naar `/config/custom_components/` en herstart Home Assistant. Een
update doe je op dezelfde manier.
<!-- ha-marketplace:exclude-end -->

### Koppelen

1. *Instellingen → Apparaten & diensten → Integratie toevoegen → Adlar Castra Heatpump*.
2. Kies de verbinding:
   - **Modbus** (Aurora I/II of III): IP-adres van de gateway, TCP-poort (meestal `502`) en Modbus Unit ID (meestal
     `1`). Per adres en Unit ID kan één warmtepomp gekoppeld worden.
   - **Tuya**: Device ID, Local Key, lokaal IP-adres en protocolversie.

Een Modbus-gateway bedient meestal maar één verbinding goed, en een Tuya-warmtepomp neemt één lokale verbinding
tegelijk aan. Koppel dezelfde warmtepomp dus niet tegelijk aan Homey of aan een andere integratie.

## Wat de integratie biedt

Wat de Homey-app per driver biedt, met dezelfde namen:

- **Metingen**: temperaturen, druk, debiet, vermogen, bedrijfstoestand, ontdooien, storingen; bij Aurora III ook de
  input registers. Ongeveer 130 entiteiten bij Aurora I/II via Modbus, 115 bij Aurora III en 110 bij Tuya.
- **Bediening**: aan/uit, modus, setpoints van verwarming en tapwater, stooklijn, werkstand. Aurora III: tapwater,
  stille modus en geforceerde bijverwarming; aan/uit van de zone alleen met de experimentele instelling. Aurora I/II
  via Modbus: ook [regelen op inlaat of uitlaat](docs/werken-met-home-assistant.md#waterregeling-inlaat-of-uitlaat)
  (P116), niet in de Homey-app.
- **COP en energie**: COP nu en gemiddeld per dag, week en maand, SCOP volgens EN 14825, energie en kosten, externe
  kWh-meter. Het gemiddelde is de totale warmte gedeeld door de totale stroom, inclusief ontdooien en zonder stilstand
  en koelen. De dag-COP verschijnt na een halfuur draaien, de week-COP na 3 dagen en de maand-COP na 14 dagen.
- **Compressor en warmte** (niet in de Homey-app): warmteafgifte en ΔT van nu, en starts, draaiuren, gemiddelde
  looptijd en geleverde warmte, geteld vanaf de installatie van deze versie. Uitleg in
  [Werken met de integratie](docs/werken-met-home-assistant.md#compressor-en-warmte).
- **Adaptieve regeling** op de binnentemperatuur: stooklijn met positionele PI of klassiek stapsgewijs, zelflerend
  gebouwmodel, voorverwarmen, afgiftevertraging, wind- en zoncorrectie, optimalisatie op energieprijs en COP.
- **Inzichten**: gebouwinzichten met aanbevelingen, gezondheidscheck van de capabilities, prestatierapport.
- **Expertfuncties** van het Homey-dashboard als acties: registers en P/L-parameters lezen en schrijven,
  wijzigingslog, registercache.

Entiteiten heten naar de integratie, het apparaat (de driver: `tuya`, `modbus` voor Aurora I/II of `aurora3`) en
hun capability in de Homey-app: `measure_temperature.outlet` van een Aurora I/II via Modbus wordt
`sensor.adlar_heatpump_modbus_measure_temperature_outlet`. Zo staan meerdere koppelingen naast elkaar zonder `_2`.

## Instellingen

Alle instellingen van de Homey-app staan in *Configureren* bij de integratie, in stappen per groep van de app
(verbinding, pollen, COP, adaptieve regeling, gebouwmodel, prijzen, enzovoort). Een gewijzigde instelling werkt
direct; alleen verbinding en pollen starten de verbinding opnieuw. *Adaptieve regeling aan* en *Regelmodus* zijn
daarnaast een schakelaar en een keuzelijst op het apparaat.

## Automatiseringen

De flowkaarten van de Homey-app zijn er ook:

| Homey | Home Assistant | Aurora I/II Modbus | Aurora III | Tuya |
| --- | --- | --- | --- | --- |
| Triggers | Apparaattriggers | 44 | 38 | 43 |
| Condities | Apparaatvoorwaarden ("is / is niet") | 25 | 24 | 29 |
| Acties | Acties van de integratie | 16 | 12 | 16 |

Externe gegevens (vermogen, debiet, buiten- en binnentemperatuur, energieprijzen, wind, zon) stuur je met de acties
`adlar_heatpump.receive_external_*`, de gewenste binnentemperatuur met `set_desired_indoor_temperature`.

Hoe je de kaarten in automatiseringen gebruikt, met voorbeelden: [Flowkaarten in Home Assistant](docs/flowkaarten.md)
en [Externe gegevens doorgeven](docs/externe-gegevens.md).

## Acties

Naast de flowkaarten, met uitleg in *Ontwikkelhulpmiddelen → Acties*:

- **Modbus**: `get_registers`, `read_register` (bij Aurora III met `is_input` voor de input registers),
  `write_register`, `get_register_changelog`, `get_register_cache`, `get_modbus_stats`; alleen Aurora I/II:
  `get_parameter_ranges`, `read_parameter_ranges`, `read_parameter_bank_block`, `set_diy_heating_curve`,
  `get_p_parameters`.
- **Tuya**: `tuya_get_capabilities`, `tuya_get_datapoints`, `tuya_get_changes`, `tuya_get_events`,
  `tuya_get_heating_curve`, `tuya_send_command`, `tuya_get_command`.

> `write_register` en `tuya_send_command` schrijven rechtstreeks naar de warmtepomp, met alleen de controles die de
> Homey-app ook doet. Bij Aurora III is dat alleen adres en waarde.

De belangrijkste P-parameters van Aurora I/II via Modbus pas je zonder acties aan, met controle van het bereik:
[P-waarden (installateur)](docs/werken-met-home-assistant.md#p-waarden-installateur).

Heb je meer dan één warmtepomp gekoppeld, geef dan `config_entry_id` mee.

## Documentatie

- [Werken met de integratie in Home Assistant](docs/werken-met-home-assistant.md): entiteiten, instellingen,
  meldingen, herstart en overstappen van Homey
- [Flowkaarten in Home Assistant](docs/flowkaarten.md): triggers, voorwaarden en acties van de Homey-app in
  automatiseringen, met het advies van de adaptieve regeling als voorbeeld
- [Externe gegevens doorgeven](docs/externe-gegevens.md): binnentemperatuur, vermogen, buitentemperatuur, wind, zon
  en energieprijzen
- Wat de onderdelen doen: de [gebruikershandleidingen van de Homey-app](https://github.com/hhi/org.hhi.adlar-heatpump/blob/main/docs/README.nl.md)

## Hulp

Werkt iets niet? [Meld het](https://github.com/hhi/org.hhi.ha-adlar-heatpump/issues) met de verbinding, de versie van
de integratie en wat je deed. Zet voor details de logging van `custom_components.adlar_heatpump` op `debug`.

## Voor ontwikkelaars

- Tests zonder warmtepomp: `pip install -r requirements_test.txt` en `python -m pytest tests` vanuit de root
  (Python 3.14). De tests draaien tegen nagebootste warmtepompen (`tests/fake_adlar.py`, `tests/fake_adlar3.py`,
  `tests/fake_bridge.py`, `tests/fake_tuya.py`).
- `sh tools/hoofdrepo.sh` pakt de Homey-app op de versie uit `tools/HOOFDREPO_VERSIE` uit in `build/hoofdrepo`.
  Daarop draaien de generatoren (`tools/generate_*.py`: registers, capabilities, instellingen, flowkaarten,
  vertalingen) en de gouden tests (`tools/golden_*`, uitkomsten in `tests/golden/`). Zonder `build/hoofdrepo` slaan
  alleen de bronbewaking en één taaltest over.
- Opzet en voortgang: [docs/plan.md](docs/plan.md).

## Credits

**Dank aan [B0bWa](https://github.com/B0bWa) voor het idee en de uitvoering!** B0bWa bracht de Homey-app
naar Home Assistant, met [next_heatpump_homey](https://github.com/B0bWa/next_heatpump_homey): een integratie voor de
Heative Next R290, een warmtepomp uit de SolarEast TC-serie die via Tuya en Modbus aan te sturen is. Die integratie
diende als gids voor wat in Home Assistant kan.

## Herkomst en licentie

Een port van de Homey-app [Adlar Castra Warmtepomp](https://github.com/hhi/org.hhi.adlar-heatpump); de Homey-app is
leidend. GPL-3.0, zoals de Homey-app ([LICENSE](LICENSE)).
