# Externe gegevens doorgeven

De Homey-app kan meetwaarden van andere apparaten gebruiken: de binnentemperatuur voor de adaptieve regeling, een
kWh-meter voor een nauwkeurigere COP, de buitentemperatuur, wind, zon en energieprijzen. In Homey stuur je die met
een flow door; in Home Assistant met een automatisering die een actie van de integratie aanroept.

Waarvoor de app elke waarde gebruikt, staat in de documentatie van de Homey-app:

- [Externe bronnen aansluiten](https://github.com/hhi/org.hhi.adlar-heatpump/blob/main/docs/setup/guide/EXTERNAL_SOURCES_SETUP.nl.md)
- [Adaptieve temperatuurregeling](https://github.com/hhi/org.hhi.adlar-heatpump/blob/main/docs/setup/guide/ADAPTIVE_CONTROL_GUIDE.nl.md)
- [COP-berekening](https://github.com/hhi/org.hhi.adlar-heatpump/blob/main/docs/COP%20calculation/COP-calculation.md)
  en [externe vermogensmeting voor de COP](https://github.com/hhi/org.hhi.adlar-heatpump/blob/main/docs/setup/COP%20flow-card-setup.nl.md)

## De acties

| Homey-kaart (Dan) | Actie in Home Assistant | Veld | Eenheid |
| --- | --- | --- | --- |
| Stuur binnentemperatuur naar warmtepomp | `adlar_heatpump.receive_external_indoor_temperature` | `temperature_value` | °C |
| Stuur vermogensgegevens naar warmtepomp | `adlar_heatpump.receive_external_power_data` | `power_value` | W |
| Stuur doorstroom gegevens naar warmtepomp | `adlar_heatpump.receive_external_flow_data` | `flow_value` | L/min |
| Stuur buitentemperatuur naar warmtepomp | `adlar_heatpump.receive_external_ambient_data` | `temperature_value` | °C |
| Stuur windsnelheid naar warmtepomp | `adlar_heatpump.receive_external_wind_data` | `wind_speed` | km/u |
| Stuur zonnepaneel vermogen naar warmtepomp | `adlar_heatpump.receive_external_solar_power` | `power_value` | W |
| Stuur zonnestraling naar warmtepomp | `adlar_heatpump.receive_external_solar_radiation` | `radiation_value` | W/m² |
| Stuur energieprijzen naar warmtepomp | `adlar_heatpump.receive_external_energy_prices` | `prices_json` | €/kWh per uur, als JSON |
| Gewenste binnentemperatuur instellen | `adlar_heatpump.set_desired_indoor_temperature` | `temperature` | °C (15–25) |

De acties werken voor alle drie de drivers; de integratie kiest de kaart van de driver van de warmtepomp. Met meer
dan één warmtepomp geef je `config_entry_id` mee (in de editor: *Warmtepomp*). De controles zijn die van de
Homey-app: een waarde buiten het toegestane bereik, zoals een windsnelheid boven 200 km/u, geeft een foutmelding.

Wat de integratie ontvangen heeft, zie je in de entiteiten van de warmtepomp, zoals *Externe binnentemperatuur*,
*Externe Vermogen Meting*, *Externe Buitentemperatuur* en *Energieprijs (dit uur)*.

## Het patroon

In Homey: *Als de meetwaarde verandert → Dan stuur de waarde naar de warmtepomp*. In Home Assistant is dat een
trigger op de toestand van de bronsensor en de actie met de nieuwe waarde:

```yaml
alias: Warmtepomp - binnentemperatuur doorgeven
triggers:
  - trigger: state
    entity_id: sensor.binnentemperatuur
conditions:
  # Alleen een getal doorsturen, niet "unavailable" of "unknown"
  - condition: template
    value_template: "{{ trigger.to_state.state | is_number }}"
actions:
  - action: adlar_heatpump.receive_external_indoor_temperature
    data:
      temperature_value: "{{ trigger.to_state.state | float }}"
mode: queued
```

Vervang `sensor.binnentemperatuur` door je eigen sensor. Op dezelfde manier stuur je de andere waarden door, met de
actie en het veld uit de tabel.

Let op de eenheid van je bron:

- een vermogenssensor in kW reken je om naar W: `{{ trigger.to_state.state | float * 1000 }}`;
- een windsnelheid in m/s naar km/u: `{{ trigger.to_state.state | float * 3.6 }}`.

Geeft een sensor elke paar seconden een nieuwe waarde, dan kun je ook op een vast moment sturen, bijvoorbeeld elke
minuut met `trigger: time_pattern` en `minutes: "/1"`, en de waarde lezen met `states('sensor.…')`.

## Binnentemperatuur

De adaptieve regeling werkt alleen met een binnentemperatuur; stuur die bij elke verandering door. Zet je de regeling
aan voordat er een binnentemperatuur is, dan gaat de schakelaar weer uit en zegt een melding waarom. Een waarde van
precies 0 °C wordt geweigerd: dat is vrijwel altijd een ontbrekende meting, bijvoorbeeld door `float(0)`. Een sensor die
gestopt is, herkent de app aan een waarde die niet meer verandert: blijft de ontvangen binnentemperatuur 12 uur
gelijk, dan krijg je een melding (in Home Assistant onder *Meldingen*); na 24 uur gebruiken de regeling en het
leren hem niet meer, tot er weer een andere waarde binnenkomt.

Het gemiddelde van meer kamers:

```yaml
triggers:
  - trigger: state
    entity_id:
      - sensor.temperatuur_woonkamer
      - sensor.temperatuur_keuken
actions:
  - action: adlar_heatpump.receive_external_indoor_temperature
    data:
      temperature_value: >
        {{ (states('sensor.temperatuur_woonkamer') | float
            + states('sensor.temperatuur_keuken') | float) / 2 }}
```

Zie ook *Meerdere kamers (gemiddelde)* in de
[handleiding adaptieve temperatuurregeling](https://github.com/hhi/org.hhi.adlar-heatpump/blob/main/docs/setup/guide/ADAPTIVE_CONTROL_GUIDE.nl.md).

## Gewenste binnentemperatuur

De temperatuur die de adaptieve regeling nastreeft, zet je op één van twee manieren:

- met de entiteit *Binnentemperatuur gewenst* (`number.adlar_heatpump_<driver>_target_temperature_indoor`), op het
  dashboard of met `number.set_value`;
- met de actie `adlar_heatpump.set_desired_indoor_temperature`, bijvoorbeeld in een automatisering voor dag en
  nacht.

Is de gewenste binnentemperatuur leeg terwijl de regeling aanstaat, dan is er geen advies en krijg je daar één melding
van.

## Energieprijzen

`prices_json` is tekst met de uurprijzen in €/kWh, in een van twee vormen (zoals de Homey-kaart):

- een lijst, waarbij de plaats in de lijst de uren vanaf nu telt (0 is het huidige uur):
  `[0.11, 0.10, 0.09, …]`;
- een object met de uren vanaf nu als sleutel: `{"0": 0.11, "1": 0.10, …}`.

Hoe je die tekst maakt, hangt af van de integratie die je prijzen levert. Heeft je prijssensor bijvoorbeeld een
attribuut met de prijzen per uur vanaf het huidige uur als lijst van getallen, dan volstaat:

```yaml
actions:
  - action: adlar_heatpump.receive_external_energy_prices
    data:
      prices_json: "{{ state_attr('sensor.energieprijzen', 'prijzen_per_uur') | to_json }}"
```

Controleer na het versturen de entiteiten *Energieprijs (dit uur)* en *Energieprijzen (24u)*.

### Kwartierprijzen

De integratie rekent met één prijs per uur. Een lijst met kwartierprijzen leest ze ook als uurprijzen, en dan kloppen de
tijden niet meer. Reken kwartierprijzen daarom eerst om naar het gemiddelde per uur. Begint de lijst bij het huidige uur:

```yaml
actions:
  - action: adlar_heatpump.receive_external_energy_prices
    data:
      prices_json: >-
        {{ state_attr('sensor.energieprijzen', 'prijzen_per_kwartier')
           | batch(4) | map('average') | map('round', 5) | list | to_json }}
```

Begint de lijst om middernacht, sla dan de voorbije uren over. Anders geldt de prijs van middernacht als die van nu:

```yaml
actions:
  - action: adlar_heatpump.receive_external_energy_prices
    data:
      prices_json: >-
        {% set uur = ((as_timestamp(now()) - as_timestamp(today_at())) // 3600) | int %}
        {{ state_attr('sensor.energieprijzen', 'prijzen_per_kwartier')[uur * 4:]
           | batch(4) | map('average') | map('round', 5) | list | to_json }}
```

Bij een lijst met uurprijzen vanaf middernacht is het `[uur:]`, zonder `batch` en `map`.

*Energieprijs (dit uur)* wijkt daardoor af van de kwartierprijs bij je leverancier.

### Kale prijzen of all-in prijzen

De integratie ziet de prijzen die je doorgeeft als kale marktprijzen. Btw, inkoopvergoeding en energiebelasting telt ze
er zelf bij op, afhankelijk van *Prijsberekening modus* in de groep *Energieprijs Optimalisatie*. Kies daarom een van
deze twee:

| Je geeft door | BTW-percentage, inkoopvergoeding en energiebelasting |
|---|---|
| kale marktprijzen | vul je eigen waarden in |
| all-in prijzen | zet ze alle drie op 0 |

Geef je all-in prijzen door en laat je de toeslagen staan, dan tellen ze dubbel: de getoonde prijs en de berekende
kosten zijn dan te hoog.

Staan de *Prijsdrempels* op *Vast*, dan vergelijkt de integratie ze met de prijzen die je doorgeeft. De
standaardwaarden horen bij kale marktprijzen; pas ze aan als je all-in prijzen doorgeeft, of kies *Automatisch*.
