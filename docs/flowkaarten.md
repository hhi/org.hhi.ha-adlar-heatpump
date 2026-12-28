# Flowkaarten van de Homey-app in Home Assistant

De integratie biedt de flowkaarten van de Homey-app
[Adlar Castra Warmtepomp](https://github.com/hhi/org.hhi.adlar-heatpump) ook in Home Assistant aan. Wat een kaart
doet, wanneer hij afgaat en welke keuzes hij heeft, staat in de documentatie van de Homey-app; deze pagina gaat
alleen over hoe je de kaarten in Home Assistant gebruikt.

Documentatie van de Homey-app over de kaarten zelf:

- [Flowkaartcatalogus](https://github.com/hhi/org.hhi.adlar-heatpump/blob/main/docs/setup/guide/FLOW_CARDS_CATALOG.nl.md),
  per driver: [Aurora I/II Modbus](https://github.com/hhi/org.hhi.adlar-heatpump/blob/main/docs/setup/guide/flow-catalog/aurora-i-ii.nl.md),
  [Aurora III Modbus](https://github.com/hhi/org.hhi.adlar-heatpump/blob/main/docs/setup/guide/flow-catalog/aurora-iii.nl.md)
  en [Tuya](https://github.com/hhi/org.hhi.adlar-heatpump/blob/main/docs/setup/guide/flow-catalog/tuya.nl.md)
- [Homey Flows voor je warmtepomp](https://github.com/hhi/org.hhi.adlar-heatpump/blob/main/docs/setup/guide/FLOW_CARDS_GUIDE.nl.md)
  en [Geavanceerde flowkaarten](https://github.com/hhi/org.hhi.adlar-heatpump/blob/main/docs/setup/advanced-control/ADVANCED_FLOWCARDS_GUIDE.nl.md)
- [Adaptieve temperatuurregeling](https://github.com/hhi/org.hhi.adlar-heatpump/blob/main/docs/setup/guide/ADAPTIVE_CONTROL_GUIDE.nl.md)

Externe meetwaarden doorgeven (binnentemperatuur, vermogen, prijzen) staat apart in
[Externe gegevens doorgeven](externe-gegevens.md).

## Van Homey naar Home Assistant

| Homey | Home Assistant | In de automatiseringseditor | In YAML |
| --- | --- | --- | --- |
| **Als**-kaart (trigger) | Apparaattrigger | *Trigger toevoegen → Apparaat*, kies de warmtepomp en de kaart | `trigger: device`, `domain: adlar_heatpump`, `type: <kaart-id>` |
| **En**-kaart (voorwaarde) | Apparaatvoorwaarde | *Voorwaarde toevoegen → Apparaat* | `condition: device`, `domain: adlar_heatpump`, `type: <kaart-id>`, `outcome: is` of `is_not` |
| **Dan**-kaart (actie) | Actie van de integratie | *Actie toevoegen*, zoek op *Adlar Castra Heatpump* | `action: adlar_heatpump.<actienaam>` |
| Tag van een Als-kaart | Variabele van de trigger | In een sjabloon | `{{ trigger.tokens.<tag> }}` |
| Tags die een Dan-kaart teruggeeft | Antwoord van de actie | *Antwoordvariabele* bij de actie | `response_variable: <naam>` |
| Algemene kaarten per capability, zoals "De temperatuur is veranderd" | Triggers en voorwaarden van Home Assistant zelf op de entiteit | *Entiteit → Toestand* of *Numerieke toestand* | `trigger: state` of `trigger: numeric_state` |

De laatste regel is het grootste verschil. De catalogus van de Homey-app toont naast de kaarten van de app ook de
kaarten die Homey zelf voor elke capability maakt. In de catalogus staat bij een kaart van de app *Adlar*; alleen
die kaarten bestaan in Home Assistant. Voor de rest gebruik je de entiteiten: elke capability is een entiteit, zoals
`sensor.adlar_heatpump_modbus_measure_temperature_outlet` (zie [Werken met Home Assistant](werken-met-home-assistant.md#entiteiten)).

## Welke kaarten er zijn

| Homey | Home Assistant | Aurora I/II Modbus | Aurora III | Tuya |
| --- | --- | --- | --- | --- |
| Triggers | Apparaattriggers | 44 | 38 | 43 |
| Voorwaarden | Apparaatvoorwaarden | 25 | 24 | 29 |
| Acties | Acties van de integratie | 16 | 12 | 16 |

Daarnaast zijn er de negen acties om externe gegevens door te geven (`receive_external_*` en
`set_desired_indoor_temperature`), zie [Externe gegevens doorgeven](externe-gegevens.md).

De editor toont alleen de kaarten van de driver van het gekozen apparaat, met de titel en de keuzes uit de
Homey-app in de taal van Home Assistant (Nederlands, Engels, Duits of Frans; anders Engels).

### Namen

- **Triggers en voorwaarden** heten in YAML precies zoals het kaart-ID in de catalogus, inclusief een achtervoegsel
  van de driver: `ambient_temperature_changed_modbus` (Aurora I/II), `ambient_temperature_changed_aurora3`
  (Aurora III) en `ambient_temperature_changed` (Tuya).
- **Acties** heten naar het kaart-ID zonder `_modbus` of `_aurora3`: de kaart `set_target_temperature_modbus` is de
  actie `adlar_heatpump.set_target_temperature`. Eén actie bedient zo alle drivers; de integratie kiest de kaart van
  de driver van de warmtepomp. Uitzondering: `set_heating_mode_aurora3` blijft apart, omdat Aurora III andere modi
  heeft dan Aurora I/II en Tuya.
- Een actie die een driver niet heeft (zoals `set_silent_mode` bij Aurora I/II) geeft een foutmelding.

## Apparaattriggers

Kies in de editor de warmtepomp als apparaat en daarna de kaart. Velden van de kaart, zoals *boven / onder* en een
drempel, verschijnen eronder. Ze werken zoals in Homey: de app laat de automatisering alleen starten als de
waarden passen.

Een trigger gaat af wanneer de Homey-app de kaart zou triggeren. Sommige kaarten hebben gegevens nodig die er niet
altijd zijn: prijskaarten gaan pas af als er energieprijzen binnenkomen, en de kaarten van het gebouwmodel pas als
het model genoeg heeft geleerd.

De tags van de kaart staan in `trigger.tokens`; de titel van de kaart in `trigger.description`. Welke tags een
kaart heeft, zie je in de catalogus van de Homey-app of in de trace van een automatisering die gestart is.

Voorbeeld: een melding bij een nieuw gebouwinzicht (alle drivers, zonder velden).

```yaml
alias: Warmtepomp - nieuw gebouwinzicht
triggers:
  - trigger: device
    domain: adlar_heatpump
    device_id: <device-id van je warmtepomp>
    type: building_insight_detected
actions:
  - action: persistent_notification.create
    data:
      title: >-
        Gebouwinzicht: {{ {'insulation_performance': 'isolatie', 'pre_heating': 'voorverwarmen',
        'thermal_storage': 'warmteopslag'}.get(trigger.tokens.category, trigger.tokens.category) }}
      message: "{{ trigger.tokens.insight }}"
```

De tag `recommendation` heeft dezelfde tekst als `insight`. Gebruik er dus een van de twee, anders staat de tekst dubbel
in de melding.

Het `device_id` vult de editor zelf in. Wil je de YAML zien of overnemen, maak de trigger dan in de editor en kies
*⋮ → Bewerken in YAML*.

## Apparaatvoorwaarden

De Homey-app heeft voorwaarden met de keuze *is / is niet* in de titel, zoals "Compressor draait / gestopt". In Home
Assistant is dat het veld `outcome`: `is` (standaard) of `is_not`. De editor toont daarbij de woorden van de kaart,
zoals *draaiend* en *gestopt*.

Een voorwaarde is onwaar als de warmtepomp nog niet geladen is of als de kaart een fout geeft. In Homey stopt de
flow in dat geval ook.

```yaml
conditions:
  - condition: device
    domain: adlar_heatpump
    device_id: <device-id van je warmtepomp>
    type: compressor_running_modbus
    outcome: is
```

### Olieretour

Bij Aurora I/II via Modbus en bij Aurora III meldt de warmtepomp wanneer ze olie terugvoert naar de compressor. Daarvoor
zijn er de triggers `oil_return_started` en `oil_return_stopped`, de voorwaarde `oil_return_active_modbus` of
`oil_return_active_aurora3` en de binaire sensor *Olieretour*. Via Tuya geeft de warmtepomp dit niet door.

De stand verandert pas na twee gelijke metingen, zodat één verkeerd gelezen waarde geen automatisering start. Loopt de
olieretour al als Home Assistant start, dan toont de sensor dat, maar gaat de trigger niet af.

## Acties

De Dan-kaarten van de Homey-app zijn acties van de integratie, met de velden van de kaart. De controles en
foutmeldingen zijn die van de Homey-app: een setpoint buiten het bereik van de warmtepomp geeft een foutmelding in
plaats van een stille afronding.

Er zijn twee soorten:

- **Instelacties** sturen de warmtepomp aan, zoals `set_target_temperature`, `set_heating_curve`, `set_work_mode`
  en `set_hotwater_temperature`.
- **Reken- en rapportacties** geven hun tags terug als antwoord, zoals `calculate_preheat_time`,
  `calculate_curve_value`, `calculate_time_based_value`, `get_seasonal_mode`, `generate_performance_report` en
  `force_insight_analysis`. Vang het antwoord op met een antwoordvariabele.

Voorbeeld: elke ochtend het prestatierapport als melding.

```yaml
alias: Warmtepomp - prestatierapport
triggers:
  - trigger: time
    at: "08:00:00"
actions:
  - action: adlar_heatpump.generate_performance_report
    response_variable: rapport
  - action: persistent_notification.create
    data:
      title: "Prestatierapport: {{ rapport.overall_score }} ({{ rapport.rating }})"
      message: "{{ rapport.summary }}"
```

In *Ontwikkelhulpmiddelen → Acties* kun je elke actie met de hand uitvoeren en het antwoord bekijken.

### Meer dan één warmtepomp

Een actie kiest zelf de warmtepomp als er maar één gekoppeld is. Zijn het er meer, geef dan het veld
`config_entry_id` mee; in de editor is dat de keuzelijst *Warmtepomp*. Triggers en voorwaarden hebben dat niet
nodig, die horen al bij een apparaat.

## Recept: het advies van de adaptieve regeling uitvoeren

De adaptieve regeling schrijft het setpoint niet zelf. Ze berekent een advies, en een eigen automatisering voert
dat uit, net als een flow in Homey. Zonder zo'n automatisering verandert er niets aan de warmtepomp. Hoe de regeling
werkt en welke instellingen er zijn, staat in de
[handleiding adaptieve temperatuurregeling](https://github.com/hhi/org.hhi.adlar-heatpump/blob/main/docs/setup/guide/ADAPTIVE_CONTROL_GUIDE.nl.md).

De regeling heeft een binnentemperatuur nodig; die stuur je met een eigen automatisering door, zie
[Externe gegevens doorgeven](externe-gegevens.md#binnentemperatuur).

Het advies komt met de trigger *Adaptieve regeling beveelt temperatuur aanpassing aan*
(`temperature_adjustment_recommended`). Die gaat alleen af als er een aanpassing nodig is. Tags:
`recommended_temperature` (het aanbevolen setpoint), `current_temperature`, `adjustment`, `reason`,
`building_model_confidence` (betrouwbaarheid van het gebouwmodel, 0–100) en `control_mode`.

**Tuya en Aurora III**: zet het setpoint met `set_target_temperature`.

```yaml
alias: Warmtepomp - advies uitvoeren
triggers:
  - trigger: device
    domain: adlar_heatpump
    device_id: <device-id van je warmtepomp>
    type: temperature_adjustment_recommended
conditions:
  # Optioneel: alleen uitvoeren als het gebouwmodel betrouwbaar genoeg is
  - condition: template
    value_template: "{{ trigger.tokens.building_model_confidence | float(0) >= 50 }}"
actions:
  - action: adlar_heatpump.set_target_temperature
    data:
      temperature: "{{ trigger.tokens.recommended_temperature }}"
      decimal_handling: round
```

**Aurora I/II via Modbus**: het advies volgt de modus van de warmtepomp (het verwarmings-setpoint in de
verwarmingsmodi, het vloerverwarmings-setpoint in de vloerverwarmingsmodi). Gebruik daarom
`set_setpoint_for_mode` met `target: auto`, zoals de Homey-app aanraadt:

```yaml
actions:
  - action: adlar_heatpump.set_setpoint_for_mode
    data:
      temperature: "{{ trigger.tokens.recommended_temperature }}"
      target: auto
      decimal_handling: round
```

Het advies staat ook in de entiteit *Gesimuleerde Doeltemperatuur*
(`sensor.adlar_heatpump_<driver>_adlar_simulated_target`). Die staat op *onbekend* zolang er geen advies berekend
is:

- de adaptieve regeling staat uit;
- de gemeten of de gewenste binnentemperatuur ontbreekt;
- de gemeten binnentemperatuur is 24 uur precies gelijk gebleven (alleen bij de regelmodus *Klassiek (stapsgewijs)*);
- de warmtepomp staat niet in een verwarmingsmodus;
- de berekening is mislukt; de volgende regelronde probeert het opnieuw.

Lees je de entiteit zelf in een automatisering, controleer dan eerst met `has_value` of er een advies is; `float(0)`
zou van *onbekend* 0 °C maken. De automatiseringen hierboven gebruiken de waarde uit de trigger en hebben hier geen
last van.

De trigger *Gesimuleerde temperatuur bijgewerkt* (`adaptive_simulation_update`) gaat elke regelronde (5 minuten)
af, ook zonder aanpassing, en is bedoeld om te volgen of te loggen.

Zet de adaptieve regeling aan met de schakelaar *Adaptieve regeling aan* op het apparaat of in *Configureren*.

## Wat anders is dan in Homey

- **Geen kaarten per capability**: gebruik triggers en voorwaarden op de entiteiten (zie de tabel bovenaan).
- **Logica en vertragingen** doe je met de middelen van Home Assistant: voorwaarden, *Kiezen*, *Wachten* en
  sjablonen, in plaats van de logicakaarten en tags van Homey.
- **Zelfherstel van kaarten** uit de Homey-app is niet overgenomen. In Homey zet de app een kaart na 50 fouten per
  uur een uur lang uit; hier start een automatisering bij een fout gewoon niet.
- **Eén verbinding tegelijk**: draai dezelfde warmtepomp niet tegelijk in Homey en Home Assistant. Zet je flows in
  Homey uit als je overstapt; anders voeren beide het advies uit en verdringen ze elkaars verbinding.
