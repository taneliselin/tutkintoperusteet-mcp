# tutkintoperusteet-mcp

Epävirallinen MCP-palvelin Opetushallituksen ePerusteet-datalle (perustutkinnot, ammattitutkinnot, erikoisammattitutkinnot). Ei ole Opetushallituksen tuote. Lukee paikallista SQLite-indeksiä.

## Asennus

Python 3.10+. Testattu Linuxilla ja Windowsilla.

```
pip install .
```

## Indeksi

Hakee perusteet ePerusteet-rajapinnasta ja rakentaa indeksin:

```
tutkintoperusteet-mcp build-index --fetch --raw raw --out tutkintoperusteet.sqlite
```

Indeksiä ei jaeta tämän projektin mukana: jokainen rakentaa oman. Uusi ajo hakee vain muuttuneet perusteet. Ensimmäinen haku tyhjään välimuistiin kesti kehityksen aikana noin 15-20 minuuttia.

## Käynnistys

```
tutkintoperusteet-mcp serve --index tutkintoperusteet.sqlite
```

Claude Desktop (`claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "tutkintoperusteet": {
      "command": "tutkintoperusteet-mcp",
      "args": ["serve", "--index", "/polku/tutkintoperusteet.sqlite"]
    }
  }
}
```

Indeksin polun voi antaa myös ympäristömuuttujalla `TUTKINTOPERUSTEET_INDEX`.

## Työkalut

| Työkalu | Kuvaus |
|---|---|
| `search_perusteet` | Hae perusteita nimellä, diaarinumerolla tai koulutustyypillä |
| `get_peruste` | Perusteen tiedot ja laajuudet |
| `list_tutkinnon_osat` | Perusteen osat (rajaus nimikkeellä, osaamisalalla, pakollisuudella) |
| `get_tutkinnon_osa` | Osan vaatimukset ja arviointi |
| `get_arviointikriteerit` | Osan arviointikriteerit litteänä listana |
| `find_criteria` | Tekstihaku vaatimuksiin ja kriteereihin |
| `coverage_report` | Kuinka suuren osan tutkinnosta valitut osat kattavat |
| `diff_perusteet` | Kahden perusteen erotus |

Perusteen voi antaa id:nä tai diaarinumerona (esim. OPH-6216-2025) ja tutkinnon osan id:nä tai nimenä.

## Rajoitukset

- Epävirallinen projekti. Ei Opetushallituksen tuote eikä viranomaisen tulkinta.
- Kattaa vain perustutkinnot, ammattitutkinnot ja erikoisammattitutkinnot.
- Tiedot ovat yhtä tuoreita kuin viimeisin indeksin rakennus. Perusteet voivat muuttua nopeasti, joten päivitä indeksi itse.
- `find_criteria` on sanahaku (taivutusten sieto), ei merkitykseen perustuva haku. Näytetty ote ei aina sisällä kaikkia hakusanoja. Yleisten asteikkojen kriteereitä ei indeksoida osakohtaisesti.
- Kehitys ja testit on ajettu Python 3.13:lla. Muita Python-versioita (3.10-3.12) ei ole ajettu systemaattisesti. Ei CI:tä.

## Käyttö ja vastuu

- Data on Opetushallituksen. Rajapinnalle ei ole määritelty lisenssiä eikä käyttöehtoja (OPH:n ePerusteet-tiimi, marraskuu 2026). Koodi on MIT, mutta valmista indeksiä ei saa jakaa eteenpäin: jokainen rakentaa omansa.
- Hae kohtuudella: päivitä ajastetusti ja harvoin, älä pollaa, vältä ruuhkahuippuja. Työkalu käyttää välimuistia ja hakee vain muuttuneet perusteet. Rajapinnan rakenne voi muuttua.
- Vastaukset ovat perusteen tekstiä. Tekoälyn yhteenveto ei ole viranomaisen tulkinta: tarkista alkuperäinen peruste, erityisesti työturvallisuuden vaatimukset. Vastauksissa on `lahdeviite` (tunniste, nimi, päätöspäivä, versio, lähdelinkki), jolla lähde mainitaan.

## Lisenssi

MIT
