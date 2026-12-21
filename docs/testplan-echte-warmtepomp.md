# Testplan: de integratie op een echte warmtepomp

Doel: aantonen dat de integratie in Home Assistant hetzelfde doet als de Homey-app, eerst alleen lezend, daarna
stap voor stap bedienend. Elke fase heeft een duidelijk stoppunt; ga pas door als de fase klopt.

## Waarom dit veilig kan beginnen

- Met de standaardinstellingen schrijft de integratie niets naar de warmtepomp. Ook de adaptieve regeling schrijft
  het setpoint niet zelf: ze berekent een advies (*Gesimuleerde Doeltemperatuur*), en alleen een eigen automatisering
  voert dat uit, zoals een flow in Homey. Schrijven begint dus altijd bij iemand: een bediening, een automatisering,
  een actie of een gewijzigde instelling.
  `tests/test_no_writes_by_default.py` bewaakt dat voor alle drie de drivers.
- De Local Key van Tuya komt niet in het logboek van de integratie.

## Eén verbinding tegelijk

Een Tuya-warmtepomp neemt maar één lokale verbinding tegelijk aan, en een Modbus-gateway bedient er meestal ook
maar één goed. Homey en Home Assistant mogen dus niet tegelijk met dezelfde warmtepomp verbonden zijn: ze
verdringen elkaar, wat bij beide tot uitval en herverbindingen leidt.

Zet daarom tijdens de test de Homey-app (of het apparaat in Homey) uit. Gevolg: de adaptieve regeling en de flows
van Homey staan zo lang stil. De warmtepomp draait dan op zijn eigen instellingen door (setpoint, stooklijn, modus);
dat is veilig, maar niet geregeld op de binnentemperatuur.

## Fase 0: voorbereiden

1. Home Assistant 2026.2 of nieuwer (het pictogram verschijnt vanaf 2026.3).
2. Maak een back-up van Home Assistant.
3. Noteer de huidige instellingen van de warmtepomp (setpoint verwarming en tapwater, modus, stooklijn,
   werkstand), zodat je ze kunt terugzetten.
4. Houd de verbindingsgegevens bij de hand: bij Tuya Device ID, Local Key, IP-adres en protocolversie (dezelfde
   als in Homey); bij Modbus het IP-adres, de poort en de Unit ID van de gateway.

## Fase 1: installeren

1. Kopieer `custom_components/adlar_heatpump` naar `/config/custom_components/adlar_heatpump` (via de Samba-,
   SSH- of File editor-add-on).
2. Zet uitgebreide logging aan in `configuration.yaml`:

   ```yaml
   logger:
     default: warning
     logs:
       custom_components.adlar_heatpump: debug
       tinytuya: info
   ```

3. Herstart Home Assistant. Stoppunt: in het logboek staat geen fout bij het laden van `adlar_heatpump`.

## Fase 2: koppelen, alleen lezen (minstens een uur)

1. Zet de Homey-app uit (zie "Eén verbinding tegelijk").
2. *Instellingen → Apparaten & diensten → Integratie toevoegen → Adlar Castra Heatpump*, kies de verbinding en
   vul de gegevens in.
3. Bedien niets en laat de adaptieve regeling uit.
4. Controleer:
   - `binary_sensor.adlar_heatpump_<driver>_adlar_connection_active` is aan en blijft aan (`<driver>` is `tuya`,
     `modbus` voor Aurora I/II of `aurora3`);
   - temperaturen, modus, setpoint en compressorstatus komen overeen met het display van de warmtepomp en met de
     laatste waarden in Homey;
   - `sensor.adlar_heatpump_<driver>_adlar_daily_disconnect_count` loopt niet sneller op dan in Homey. Bij Tuya
     bestaat deze sensor pas als *Toon verbindingsdiagnostiek* aan staat (*Flow Kaart Afhandeling Instellingen*);
   - het logboek heeft geen herhaalde fouten of waarschuwingen.
5. Het aantal entiteiten hangt bij Tuya af van de instellingen: met de standaardinstellingen zijn het er 58; het
   gebouwmodel, de inzichten, de adaptieve regeling en de prijsoptimalisatie voegen er later meer toe.
6. Stoppunt: alles klopt na een uur. Anders: logboek bewaren (zie "Wat terugmelden") en terug naar Homey.

## Fase 3: één bediening tegelijk

Verander telkens één ding, controleer het op de warmtepomp, en zet het terug. Begin met wat de werking van de
warmtepomp niet raakt, en sla over wat je aan de warmtepomp zelf overlaat:

1. Een instelling wijzigen in het optiescherm (bijvoorbeeld een poll-interval) en controleren dat de verbinding
   blijft staan. Dit schrijft niets naar de warmtepomp.
2. Werkstand of modus wisselen en terugzetten (alleen als dat in deze tijd van het jaar kan).
3. Setpoint verwarming 1 °C omhoog en terug (`number.adlar_heatpump_<driver>_target_temperature`). Sla over als
   de warmtepomp het setpoint zelf regelt, bijvoorbeeld met een eigen stooklijn.
4. Setpoint tapwater 1 °C omhoog en terug (alleen Modbus en Aurora III; de Tuya-driver heeft het niet).

Stoppunt: elke wijziging komt aan en blijft staan, en Home Assistant toont de nieuwe waarde na de volgende poll.

## Fase 4: rekenwerk en regeling (optioneel, langer)

1. Externe gegevens: binnentemperatuur, buitentemperatuur en kWh-meter via de acties of automatiseringen, zoals de
   flows in Homey. Controleer COP en energie na een paar uur tegen Homey.
2. Pas daarna de adaptieve regeling aanzetten, met dezelfde instellingen als in Homey, en de gewenste
   binnentemperatuur invullen; zonder die waarde slaat de regeling elke cyclus over. Controleer na een paar regelcycli
   (5 minuten per cyclus) dat het advies (*Gesimuleerde Doeltemperatuur*) vergelijkbaar is met dat van Homey. Het
   setpoint verandert pas als een eigen automatisering het advies uitvoert.
3. Een nieuwe koppeling begint met de standaardinstellingen en neemt die van Homey niet over. Leg vóór het
   vergelijken de afwijkende waarden in Homey ernaast, zoals de gewenste binnentemperatuur, *Kp* en *Ki* en de
   schakelaar *COP optimalisatie inschakelen* (staat standaard uit; zonder die schakelaar blijft het aantal
   COP-metingen 0). Gebruik ook dezelfde bron voor de buitentemperatuur.

Het gebouwmodel begint in Home Assistant opnieuw met leren; het neemt de geleerde waarden van Homey niet over.

## Terug naar Homey

1. Schakel de integratie uit (*Apparaten & diensten → Adlar Castra Heatpump → ⋮ → Uitschakelen*).
2. Zet de Homey-app weer aan en controleer dat hij verbindt.
3. Zet de genoteerde instellingen terug als iets afwijkt.

## Wat terugmelden

- Per fase: klopt of klopt niet, met wat afwijkt (entiteit, waarde in Home Assistant, waarde op de warmtepomp of in
  Homey).
- Het logboek (*Instellingen → Systeem → Logboeken → Volledige logboeken laden*), gefilterd op `adlar_heatpump`.
  Haal er vóór het delen IP-adressen en het Device ID uit.
