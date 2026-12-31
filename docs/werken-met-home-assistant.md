# Werken met de integratie in Home Assistant

De integratie is een port van de Homey-app
[Adlar Castra Warmtepomp](https://github.com/hhi/org.hhi.adlar-heatpump): dezelfde capabilities, instellingen,
flowkaarten en rekenlogica. Deze pagina beschrijft waar die onderdelen in Home Assistant terechtkomen en wat anders
werkt dan in Homey. Wat een onderdeel doet, staat in de documentatie van de Homey-app:
[gebruikershandleidingen](https://github.com/hhi/org.hhi.adlar-heatpump/blob/main/docs/README.nl.md).

Installeren en koppelen staan in de [README](../README.md). Zie verder:

- [Flowkaarten in Home Assistant](flowkaarten.md): triggers, voorwaarden en acties van de Homey-app in
  automatiseringen
- [Externe gegevens doorgeven](externe-gegevens.md): binnentemperatuur, vermogen, prijzen en meer

## Homey en Home Assistant naast elkaar

| Homey | Home Assistant |
| --- | --- |
| Apparaat van een driver | Apparaat van de integratie, met de driver in de naam: *Aurora I/II via Modbus*, *Aurora III via Modbus* of *Aurora I/II via Tuya* |
| Capability | Entiteit (sensor, binaire sensor, nummer, keuzelijst of schakelaar) |
| Apparaatinstellingen | *Configureren* bij de integratie |
| Flows | Automatiseringen, zie [Flowkaarten in Home Assistant](flowkaarten.md) |
| Insights | Geschiedenis en statistieken van Home Assistant |
| Meldingen van de app | *Meldingen* van Home Assistant |
| Lokaal dashboard en expertfuncties | Dashboards van Home Assistant; de belangrijkste [P-waarden](#p-waarden-installateur) staan bij *Configureren*, de overige expertfuncties zijn acties (zie de [README](../README.md#acties)) |
| Widgets | Niet overgenomen; gebruik kaarten op een dashboard van Home Assistant |

## Entiteiten

Elke capability van de Homey-app is een entiteit. De naam bestaat uit de integratie, de driver en de capability:

```text
<platform>.adlar_heatpump_<driver>_<capability>
```

met als driver `modbus` (Aurora I/II via Modbus), `aurora3` (Aurora III) of `tuya`, en een punt in de capability als
underscore. Zo wordt `measure_temperature.outlet` van een Aurora I/II via Modbus
`sensor.adlar_heatpump_modbus_measure_temperature_outlet`. Zo staan meer warmtepompen naast elkaar zonder `_2`.

- **Metingen** zijn sensoren en binaire sensoren, met de eenheden van de Homey-app.
- **Bediening** (de capabilities die je in Homey kunt instellen) zijn nummers, keuzelijsten en schakelaars, zoals
  het setpoint, de stooklijn, de bedrijfsmodus en *Binnentemperatuur gewenst*.
- **Energie**: de kWh-sensoren lopen alleen op en kun je kiezen in het energiedashboard van Home Assistant. Kies daar
  niet *Geleverde warmte*: dat is warmte, geen stroom.
- **Buffersensor (T10)** (Aurora I/II via Modbus) is de uitlezing van register 0x0074 van de warmtepomp, dat de
  fabrikant *Buffer Tank Temp* noemt. Dit is alleen de temperatuur van het buffervat als de sensor daar ook in zit;
  de integratie kan dat niet zien. De regeling gebruikt de waarde niet. Heb je er niets aan, schakel de entiteit
  dan uit.
- Capabilities die de Homey-app pas toevoegt als een functie aan staat, verschijnen in Home Assistant op dezelfde
  manier pas later.

Welke capabilities er per driver zijn, staat in de
[flowkaartcatalogus](https://github.com/hhi/org.hhi.adlar-heatpump/blob/main/docs/setup/guide/FLOW_CARDS_CATALOG.nl.md)
en de [instellingencatalogus](https://github.com/hhi/org.hhi.adlar-heatpump/blob/main/docs/setup/guide/SETTINGS_CATALOG.nl.md)
van de Homey-app.

### Waterregeling: inlaat of uitlaat

Bij Aurora I/II via Modbus kies je met *Waterregeling* op welke watertemperatuur de warmtepomp regelt. Dat is
installateursinstelling P116.

| Keuze | De doeltemperatuur geldt voor |
| --- | --- |
| Inlaat (T6, retour) | het water dat uit de woning terugkomt |
| Uitlaat (T7, aanvoer) | het water dat naar de woning gaat |

De doeltemperatuur schuift niet mee als je omschakelt. Met een doel van 45 °C op de inlaat en 5 °C verschil tussen
aanvoer en retour is de aanvoer ongeveer 50 °C; na omschakelen naar uitlaat wordt dat 45 °C. Pas het doel dus zo nodig
zelf aan, ook in een automatisering (`select.select_option` met `inlet` of `outlet`).

Een wijziging op het bedieningspaneel zie je binnen ongeveer vijf minuten.

### Compressor en warmte

Deze sensoren heeft de Homey-app niet. De warmtepomp houdt de tellers zelf niet bij; de integratie telt vanaf de eerste
start met deze versie, dus niet over de hele levensduur van de pomp.

| Sensor | Telling |
| --- | --- |
| Compressorstarts (totaal) en (24u) | Een start telt als de compressor minstens een minuut stilstond. Een korte stop tijdens het ontdooien telt niet |
| Draaiuren compressor (totaal) | Alleen de tijd met verbinding |
| Gemiddelde looptijd (24u) | Hoelang de compressor per keer draaide, van de looptijden die in de laatste 24 uur eindigden; onbekend als dat er geen zijn |
| Geleverde warmte (totaal) | Uit het debiet en het verschil tussen aanvoer en retour, zolang de compressor draait. Warmte voor het ontdooien gaat eraf, koelen telt niet mee |
| Warmteafgifte | Het vermogen aan het water nu, bij verwarmen en bij koelen; 0 als de compressor stilstaat, tijdens het ontdooien en als het water bij verwarmen kouder terugkomt, onbekend boven 40 kW (dan is een meting fout gelezen) |
| Verschil aanvoer/retour (ΔT) | Aanvoer min retour, in K; negatief bij koelen en ontdooien |

Zonder verbinding of terwijl Home Assistant opnieuw start, telt er niets. Draait de compressor ervoor en erna, dan is dat
geen nieuwe start. De geleverde warmte vraagt een gemeten debiet; zonder die meting blijft ze onbekend. Een
stroommeting is niet nodig, en de teller loopt ook door als de COP-berekening uit staat.

#### Startwaarden

Draaide de warmtepomp al voordat je de integratie installeerde, dan kun je die starts en draaiuren erbij laten tellen:
*Configureren → Compressortellers: startwaarden*. Weet je het totaal van nu, vul dan dat totaal in min wat de integratie
zelf al heeft geteld.

- De startwaarden komen alleen bij *Compressorstarts (totaal)* en *Draaiuren compressor (totaal)*. De waarden over 24 uur
  en de gemiddelde looptijd veranderen niet.
- Je kunt een startwaarde altijd nog corrigeren; de eigen telling blijft bewaard.
- Home Assistant ziet de verhoging als een eenmalige sprong in de statistiek van die dag. Die kun je rechtzetten in
  *Ontwikkelhulpmiddelen → Statistieken*.

## Instellingen

Alle instellingen van de Homey-app staan in *Instellingen → Apparaten & diensten → Adlar Castra Heatpump →
Configureren*, in stappen per groep van de app: verbinding, pollen, COP, adaptieve regeling, gebouwmodel, prijzen,
enzovoort. Uitleg per instelling:
[instellingencatalogus](https://github.com/hhi/org.hhi.adlar-heatpump/blob/main/docs/setup/guide/SETTINGS_CATALOG.nl.md)
en [configuratiehandleiding](https://github.com/hhi/org.hhi.adlar-heatpump/blob/main/docs/setup/advanced-settings/CONFIGURATION_GUIDE.nl.md).

- Een gewijzigde instelling werkt direct, zoals in Homey. Alleen de groepen *verbinding* en *pollen* starten de
  verbinding opnieuw.
- **Buffervat** (gebouwmodel): vul de inhoud in liters alleen in als het warme water vanaf de warmtepomp eerst door
  het buffervat gaat en daarna pas naar de radiatoren of vloerverwarming. Bij een zoneregeling is dat vaak zo.
  Laat 0 staan als het water eerst naar de radiatoren of vloerverwarming gaat, als je geen buffervat hebt of als je
  het niet weet.

  ```text
  Liters invullen:  warmtepomp → buffervat → radiatoren of vloer → terug
  0 laten staan:    warmtepomp → radiatoren of vloer → buffervat → terug
  ```

  Met een vat ertussen duurt het langer voordat de warmte in de kamer is. De integratie rekent eerst met 1 minuut
  extra per liter. Staat *Gebouwmodel leren inschakelen* aan, dan leert ze de werkelijke tijd daarna zelf. De
  vertraging zie je bij de sensor *ML Afgiftevertraging*. Het attribuut *Herkomst* van die sensor zegt of de waarde
  nog de *Startwaarde* is of al *Geleerd*.
- Weigert de app een waarde, dan blijft de oude staan en staat de reden in het logboek.
- *Adaptieve regeling aan* en *Regelmodus* zijn daarnaast een schakelaar en een keuzelijst op het apparaat
  (`switch.adlar_heatpump_<driver>_adaptive_control_enabled` en
  `select.adlar_heatpump_<driver>_adaptive_control_mode`), zodat je ze op een dashboard of in een automatisering
  kunt gebruiken.

### P-waarden (installateur)

Bij Aurora I/II via Modbus staan de belangrijkste installateursinstellingen van de warmtepomp zelf in *Configureren →
P-waarden (installateur)*: 33 P-parameters in vijf groepen, met de namen en bereiken van het expertdashboard van de
Homey-app.

> Een verkeerde waarde kan de warmtepomp slecht laten werken, een beveiliging uitschakelen of schade geven. Wijzig alleen
> wat je kent, en noteer de oude waarde.

- Als je een groep opent, leest de pagina de registers één voor één. De teller toont hoeveel waarden zijn gelezen
  en hoeveel registers de groep bevat. De uitlezing gebruikt dezelfde Modbus-verbinding als de periodieke metingen.
- Een drukke warmtepomp antwoordt niet altijd. De integratie probeert het register dan nog één keer. Lukt dat ook
  niet, dan slaat ze het over en leest ze de rest. Antwoorden twee registers na elkaar niet, dan stopt ze met lezen.
- Een registeradres kan op jouw warmtepomp worden geweigerd.
- Het scherm noemt de P-waarden die niet gelezen zijn en laat die velden weg. Open de groep opnieuw om het nog eens te
  proberen. De logs van Home Assistant tonen per leesfout het P-nummer, het registeradres, de wachttijd en de
  Modbus-fout.
- Na *Verzend* zie je eerst welke waarden veranderen. Pas als je dat bevestigt, schrijft de integratie, en alleen die
  waarden. Daarna leest ze ze terug; wat de warmtepomp niet bevestigt, blijft op het scherm staan.
- Alleen beheerders van Home Assistant kunnen de pagina openen.
- Alle P-waarden bij elkaar, alleen om te bekijken, staan op het tabblad *Diagnose* van de
  [dashboardkaart](https://github.com/hhi/org.hhi.ha-adlar-heatpump-card). De integratie leest ze bij elke verbinding met
  de warmtepomp. Wijzig je iets op het bedieningspaneel, dan zie je dat na *Vernieuwen*. In een eigen automatisering
  of script vraag je ze op met de actie `get_p_parameters`.
- De waarden staan in de warmtepomp, niet in de integratie. Een back-up van Home Assistant bevat ze dus niet.

Andere registers lees en schrijf je met de acties `read_register` en `write_register`.

## Wat de integratie zelf schrijft

Met de standaardinstellingen schrijft de integratie niets naar de warmtepomp. Ook de adaptieve regeling zet het
setpoint niet zelf: ze berekent een advies, en alleen een eigen automatisering voert dat uit (zie het
[recept](flowkaarten.md#recept-het-advies-van-de-adaptieve-regeling-uitvoeren)). Schrijven begint dus altijd bij
iemand: een bediening op het dashboard, een automatisering, een actie, een gewijzigde instelling of een bevestigde
P-waarde.

## Meldingen

Meldingen die de Homey-app in de tijdlijn van Homey zet, komen in Home Assistant onder *Meldingen*, met de naam van
de warmtepomp als titel. Een voorbeeld is de melding dat de binnentemperatuur al 12 uur niet verandert.

Meldingen op je telefoon maak je zelf, met een automatisering op een apparaattrigger of een entiteit en een actie
als `notify.…`.

## Herstart en update

Wat de app leert (gebouwmodel, COP-metingen, de recente regelgeschiedenis, energietotalen) bewaart de integratie
bij het stoppen van Home Assistant, en zet ze terug bij het starten. Een herstart van Home Assistant of een update
van de integratie kost dus geen geleerde gegevens.

Na een herstart duurt het even tot de verbinding met de warmtepomp terug is. Een actie in die tijd geeft de melding
dat de warmtepomp nog start; probeer het dan zo opnieuw.

Ververs na een update ook de pagina van Home Assistant in je browser. Een pagina die al open stond, kent nieuwe teksten
nog niet en laat ze weg.

## Overstappen van Homey

Een Tuya-warmtepomp neemt maar één lokale verbinding tegelijk aan, en een Modbus-gateway bedient er meestal ook maar
één goed. Laat Homey en Home Assistant dus niet tegelijk met dezelfde warmtepomp verbinden.

1. Zet de Homey-app, of het apparaat in Homey, uit. Zet ook je flows uit die de warmtepomp aansturen.
2. Koppel de warmtepomp in Home Assistant (zie de [README](../README.md#koppelen)).
3. Neem je instellingen over in *Configureren*. Ze worden niet uit Homey overgenomen, en de integratie begint
   opnieuw met leren.
4. Bouw de flows die je nodig hebt na als automatiseringen, zie [Flowkaarten in Home Assistant](flowkaarten.md).

## Problemen zoeken

- Zet de logging van `custom_components.adlar_heatpump` op `debug`, bijvoorbeeld met *Debuglogboek inschakelen* op
  de pagina van de integratie.
- De trace van een automatisering toont de tags van een apparaattrigger en de antwoorden van acties.
- Met de acties `get_modbus_stats` (Modbus) en `tuya_get_events` (Tuya) zie je hoe de verbinding loopt.
- Meld een probleem bij de [issues van deze repository](https://github.com/hhi/org.hhi.ha-adlar-heatpump/issues),
  met de verbinding, de versie van de integratie en wat je deed.

## Niet overgenomen uit de Homey-app

- Widgets en de pagina's van het lokale dashboard van de app. De lees- en schrijffuncties ervan zijn acties
  geworden; de rest toont Home Assistant zelf.
- Het zelfherstel van flowkaarten (een kaart die na veel fouten tijdelijk uit gaat).
- De nachtstand en de fasebewaking.
