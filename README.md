# RTKBase-lite

Lichtgewicht vervanger van de RTKBase-VM: één Docker-container die met RTKLIB
`str2str` de RTCM3-correcties van een Unicore UM980 doorgeeft aan

- een **lokale NTRIP-caster** (voor een rover zoals een robotmaaier, standaard poort 2101 / mountpoint `BASE`), en
- **Onocoy** (NTRIP-server),

met een kleine webpagina voor status, satellieten, kaart en instellingen.

## Webpagina

`http://<RTK_IP>/` (gebruiker `admin`, wachtwoord uit `WEB_PASSWORD`):

- **Streams**: ontvanger (bytes, kbit/s), lokale caster (aantal clients), Onocoy (verbonden/wachten/fout)
- **Satellieten** per systeem, uit de MSM-berichten die werkelijk worden uitgezonden
- **Basispositie** op een kaart: ingestelde positie én de positie uit de uitgezonden 1005/1006, met het verschil
- **RTCM-berichten**: type, frequentie, totaal, laatst gezien
- **Instellingen**: positie, antenne, berichtenlijst, caster en Onocoy; opslaan herstart `str2str`
- **Log** van `str2str`

Instellingen staan in `/data/config.json` (in de container) en blijven bewaard.

## Installatie op Unraid (Docker-tabblad, aanbevolen)

Het image wordt door GitHub Actions gebouwd en staat op
`ghcr.io/arcidodo/rtkbase-lite:latest` (amd64 en arm64).

1. Template ophalen:
   ```
   wget -O /boot/config/plugins/dockerMan/templates-user/my-rtkbase-lite.xml https://raw.githubusercontent.com/arcidodo/rtkbase-lite/main/unraid/rtkbase-lite.xml
   ```
2. Naam van de UM980 opzoeken (USB-passthrough van een oude VM eerst uitzetten):
   ```
   ls -l /dev/serial/by-id/
   ```
3. **Docker → Add Container → Template: rtkbase-lite**. Vul bij *GNSS-ontvanger* het pad in
   **met `:/dev/gnss` erachter**, bijvoorbeeld
   `/dev/serial/by-id/usb-FTDI_FT230X_Basic_UART_XXXXXXXX-if00-port0:/dev/gnss`
   (Unraid negeert anders het doelpad uit de template). Vul verder in: een vrij IP-adres in je netwerk, een webwachtwoord en eventueel het
   Onocoy-wachtwoord. **Apply**.

Updaten: op het Docker-tabblad verschijnt "update ready" zodra er een nieuw image is;
klik op **Apply update**. Het image wordt ook wekelijks opnieuw gebouwd voor beveiligingsupdates.

## Installatie met Docker Compose (alternatief)

```
git clone https://github.com/arcidodo/rtkbase-lite.git rtkbase && cd rtkbase
cp .env.example .env && nano .env
docker compose up -d --build
```

## Belangrijke details

- `-msg` moet bij deze `str2str` (rtklibexplorer demo5) **vóór** de `-out`-opties staan,
  anders worden alleen de standaardberichten 1004,1019 verstuurd. De app regelt dat.
- **Station-ID leeg** (standaard): positie en station-ID komen uit de 1005/1006 van de UM980 zelf,
  net als bij RTKBase. **Ingevuld**: `str2str` zendt de ingestelde positie en antenne uit (`-sta`).
- Wachtwoorden mogen geen `@ : / #` of spaties bevatten (ze staan in een NTRIP-URL).
- Staat de ontvanger niet op `/dev/gnss` maar is er precies één serieel apparaat in de
  container, dan gebruikt de app dat automatisch. Bij geen of meerdere apparaten staat er
  een melding op de webpagina en in `docker logs`.
- Poort 5015 wordt intern gebruikt om de uitgezonden stream te analyseren.

## Nieuwe versie uitbrengen

Push naar `main` bouwt `latest`. Een tag `v1.2.3` bouwt daarnaast `1.2.3` en `1.2`.

## Licentie

MIT, zie `LICENSE`. Meegeleverde en gebruikte onderdelen houden hun eigen licentie:
[RTKLIB](https://github.com/rtklibexplorer/RTKLIB) (BSD-2-Clause, wordt tijdens de build gedownload) en
[Leaflet](https://leafletjs.com) (BSD-2-Clause, in `app/static/leaflet/`).
