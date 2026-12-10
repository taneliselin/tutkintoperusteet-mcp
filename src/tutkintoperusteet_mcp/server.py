"""MCP-palvelin (stdio): kahdeksan tyokalua queries-moduulin kyselyiden paalla.

Jokainen tyokalu avaa indeksin kutsukohtaisesti ja sulkee sen lopuksi, joten yhteytta ei jaeta
saikeiden tai pyyntojen valilla.
"""
import json
import os
import sqlite3
from pathlib import Path
from typing import Literal, Optional

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from . import queries
from .index import SCHEMA_VERSION

KoulutusTyyppi = Literal["perustutkinto", "ammattitutkinto", "erikoisammattitutkinto"]
Tila = Literal["voimassa", "kaikki"]
Pakollisuus = Literal["pakollinen", "valinnainen"]

INSTRUCTIONS = (
    "ePerusteet-indeksi: ammatillisten tutkintojen perusteet, tutkinnon osat, ammattitaitovaatimukset ja arviointi. "
    "Perusteen voi antaa id:nä tai diaarinumerona (esim. OPH-6216-2025) ja tutkinnon osan id:nä tai nimenä, joten erillista hakua ei tarvita, "
    "kun diaarinumero ja osan nimi tiedetään. Käytä suoraan get_tutkinnon_osa; vaatimukset ja kriteerit "
    "samalla kutsulla: get_tutkinnon_osa(..., taso='4') tai sisalla=['vaatimukset', 'kriteerit']. "
    "Tutkintonimikkeen pakolliset osat: list_tutkinnon_osat(tutkintonimike=..., pakollisuus='pakollinen'). "
    "Muutokset kahden perusteen välillä: diff_perusteet. "
    "Vastaukset ovat sivutettuja: jos truncated on true, hae lisää seuraava_alku-arvolla vain tarvittaessa. "
    "Sisältö on Opetushallituksen perusteteksti, ja viranomaismääräyksen tulkinta kuuluu viranomaiselle. "
    "Lainaa vaatimukset ja kriteerit sanatarkasti äläkä muotoile niitä uudelleen väittämiksi; erota selvästi alkuperäinen teksti ja oma yhteenveto. "
    "Mainitse lähteenä perusteen tunniste ja nimi, päätöspäivä tai versio (paatospvm, julkaisu_revisio) ja lähdelinkki (lahdeviite.url tai lahde_url_malli). "
    "Kehota tarkistamaan alkuperäinen peruste ennen päätöksiä, erityisesti työturvallisuuteen liittyvissä vaatimuksissa."
)

# Kaikki tyokalut ovat vain lukevia ja idempotentteja.
LUKU_ANNOTAATIOT = ToolAnnotations(read_only_hint=True, idempotent_hint=True, open_world_hint=False)


# Suoja: sivutus pitaa vastaukset tata pienempina; ylitys korvataan virheella.
VASTAUS_YLARAJA = 80_000


def default_index_path() -> Path:
    """TUTKINTOPERUSTEET_INDEX, muuten $XDG_CACHE_HOME/tutkintoperusteet-mcp/tutkintoperusteet.sqlite."""
    env = os.environ.get("TUTKINTOPERUSTEET_INDEX") or os.environ.get("EPERUSTEET_INDEX")
    if env:
        return Path(env)
    cache = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(cache) / "tutkintoperusteet-mcp" / "tutkintoperusteet.sqlite"


def _kutsu(index_path: Path, fn, *args, **kwargs) -> str:
    """Ajaa kyselyn ja palauttaa tuloksen tiiviina JSON-tekstina (ei sisennyksia)."""
    db = queries.open_index(index_path)
    try:
        tulos = fn(db, *args, **kwargs)
    except (queries.NotFound, ValueError) as e:
        raise ToolError(str(e)) from e
    finally:
        db.close()
    teksti = json.dumps(tulos, ensure_ascii=False, separators=(",", ":"))
    if len(teksti) > VASTAUS_YLARAJA:
        raise ToolError(f"Vastaus on liian suuri ({len(teksti)} merkkiä, raja {VASTAUS_YLARAJA}). "
                        "Rajaa kyselyä (esim. sisalla, taso, tutkintonimike) tai pienennä sivukokoa.")
    return teksti


def _tarkista_skeema(index_path: Path) -> None:
    """Nostaa ValueError-virheen, jos indeksin skeemaversio ei ole palvelimen odottama."""
    db = queries.open_index(index_path)
    try:
        try:
            rivi = db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        except sqlite3.OperationalError:
            rivi = None
    finally:
        db.close()
    versio = rivi[0] if rivi else "puuttuu"
    if versio != str(SCHEMA_VERSION):
        raise ValueError(
            f"Indeksin skeemaversio on {versio}, tarvitaan {SCHEMA_VERSION}. Rakenna indeksi uudelleen: "
            f"tutkintoperusteet-mcp build-index --fetch --raw <hakemisto> --out {index_path}")


def create_server(index_path) -> MCPServer:
    index_path = Path(index_path)
    if not index_path.is_file():
        raise FileNotFoundError(
            f"Indeksia ei loydy: {index_path}. Rakenna se: "
            f"tutkintoperusteet-mcp build-index --fetch --raw <hakemisto> --out {index_path}")
    _tarkista_skeema(index_path)

    server = MCPServer("tutkintoperusteet-mcp", instructions=INSTRUCTIONS)

    @server.tool(name="search_perusteet", description=(
        "Hakee ePerusteet-perusteita nimellä (myös tutkintonimikkeet ja osaamisalat), "
        "diaarinumerolla tai koulutustyypilla. tila='voimassa' palauttaa voimassa, siirtymäajalla "
        "ja tulevat perusteet; tila='kaikki' lisää myös poistuneet."), annotations=LUKU_ANNOTAATIOT)
    def search_perusteet(query: Optional[str] = None, diaarinumero: Optional[str] = None,
                         koulutustyyppi: Optional[KoulutusTyyppi] = None, tila: Tila = "voimassa",
                         limit: int = 20) -> str:
        return _kutsu(index_path, queries.search_perusteet, query=query, diaarinumero=diaarinumero,
                      koulutustyyppi=koulutustyyppi, tila=tila, limit=limit)

    @server.tool(name="get_peruste", description=(
        "Palauttaa perusteen tiedot: voimassaolon, laajuuden (ammatilliset ja yhteiset osat), "
        "tutkintonimikkeet, osaamisalat ja tutkinnon osien lukumäärän. peruste_id on perusteen "
        "tunniste: numeerinen id tai diaarinumero (esim. 'OPH-6216-2025')."), annotations=LUKU_ANNOTAATIOT)
    def get_peruste(peruste_id: int | str) -> str:
        return _kutsu(index_path, queries.get_peruste, peruste_id)

    @server.tool(name="list_tutkinnon_osat", description=(
        "Listaa perusteen tutkinnon osat ryhmiteltyinä. Voi rajata tutkintonimikkeellä tai "
        "osaamisalalla (koodi-URI tai nimen osa) ja pakollisuudella ('pakollinen' tai 'valinnainen'). "
        "Sivutettu: alku + max_osia (oletus 60); jos truncated on true, hae loput seuraava_alku-arvolla. "
        "Oletuksena kevyt lista (osa_id, nimi, laajuus, pakollisuus); laaja=true lisää koodit ja "
        "enintään 3 sijoitusta per osa (ryhmat_yhteensa kertoo kokonaismäärän). "
        "peruste_id: numeerinen id tai diaarinumero (esim. 'OPH-6216-2025')."), annotations=LUKU_ANNOTAATIOT)
    def list_tutkinnon_osat(peruste_id: int | str, tutkintonimike: Optional[str] = None,
                            osaamisala: Optional[str] = None,
                            pakollisuus: Optional[Pakollisuus] = None,
                            alku: int = 0, max_osia: int = 60, laaja: bool = False) -> str:
        return _kutsu(index_path, queries.list_tutkinnon_osat, peruste_id,
                      tutkintonimike=tutkintonimike, osaamisala=osaamisala, pakollisuus=pakollisuus,
                      alku=alku, max_osia=max_osia, laaja=laaja)

    @server.tool(name="get_tutkinnon_osa", description=(
        "Palauttaa yhden tutkinnon osan sisällön: vaatimukset, arvioinnin, ammattitaidon "
        "osoittamistavat ja osa-alueet. osa_id on tutkinnon osan tunniste (list_tutkinnon_osat). "
        "Parametri sisalla rajaa palautettavat osat: vaatimukset, arviointi, osoittamistavat, osa_alueet, ryhmat, kriteerit "
        "(oletus kaikki paitsi kriteerit). Anna taso (esim. '4' tai 'Hyvä 4') tai sisalla=['kriteerit'], niin "
        "arviointikriteerit tulevat samassa vastauksessa. Vaatimukset ovat ryhmittäin. "
        "Vaatimukset sivutetaan (vaatimukset_alku, vaatimukset_max, oletus 100); jos truncated on true, "
        "hae loput vaatimukset_sivutus.seuraava_alku -arvolla. peruste_id: numeerinen id tai diaarinumero; "
        "osa_id: numeerinen id tai osan nimi (tai yksiselitteinen nimen osa)."), annotations=LUKU_ANNOTAATIOT)
    def get_tutkinnon_osa(peruste_id: int | str, osa_id: int | str, sisalla: Optional[list[str]] = None,
                          vaatimukset_alku: int = 0, vaatimukset_max: int = 100,
                          taso: Optional[str] = None) -> str:
        return _kutsu(index_path, queries.get_tutkinnon_osa, peruste_id, osa_id, sisalla=sisalla,
                      vaatimukset_alku=vaatimukset_alku, vaatimukset_max=vaatimukset_max, taso=taso)

    @server.tool(name="get_arviointikriteerit", description=(
        "Palauttaa tutkinnon osan arviointikriteerit litteana listana. taso on arviointiasteikon "
        "tason koodi (esim. '4') tai otsikko (esim. 'Hyvä 4'). Jos taso jätetään pois, palautetaan kaikki tasot. "
        "Sivutettu: alku + max_rivit (oletus 60); jos truncated on true, hae loput seuraava_alku-arvolla. "
        "peruste_id: numeerinen id tai diaarinumero; osa_id: numeerinen id tai osan nimi (tai yksiselitteinen nimen osa)."), annotations=LUKU_ANNOTAATIOT)
    def get_arviointikriteerit(peruste_id: int | str, osa_id: int | str, taso: Optional[str] = None,
                               alku: int = 0, max_rivit: int = 60) -> str:
        return _kutsu(index_path, queries.get_arviointikriteerit, peruste_id, osa_id, taso=taso,
                      alku=alku, max_rivit=max_rivit)

    @server.tool(name="find_criteria", description=(
        "Kokotekstihaku tutkinnon osien vaatimuksista ja arviointikriteereistä. Palauttaa osumat "
        "ryhmiteltyinä osan mukaan: jokaisella osalla perusteet (enintään 10, perusteita_yhteensa) "
        "ja otteet (tyyppi, vaatimus_id, kohde, taso, teksti). limit = osia sivulla, enintään 50 "
        "(oletus 20); alku = sivutus. otteita_per_osa = otteita osaa kohti, 1-10 (oletus 3). "
        "Yleisten asteikkojen kriteereitä ei indeksoida osakohtaisesti, joten niistä ei löydy osumia. "
        "peruste_id (valinnainen): numeerinen id tai diaarinumero."), annotations=LUKU_ANNOTAATIOT)
    def find_criteria(query: str, peruste_id: Optional[int | str] = None,
                      koulutustyyppi: Optional[KoulutusTyyppi] = None, limit: int = 20,
                      alku: int = 0, otteita_per_osa: int = 3) -> str:
        return _kutsu(index_path, queries.find_criteria, query, peruste_id=peruste_id,
                      koulutustyyppi=koulutustyyppi, limit=limit, alku=alku,
                      otteita_per_osa=otteita_per_osa)

    @server.tool(name="coverage_report", description=(
        "Laskee, kuinka suuren osan tutkinnosta annetut tutkinnon osat kattavat: osp-summat, "
        "osuus ammatillisista osista ja kattamattomat pakolliset ammatilliset osat. osa_ids ovat "
        "tutkinnon osien osa_id-arvoja. Anna tutkintonimike (tai osaamisala), jotta kattamattomat "
        "koskevat vain sen pakollisia osia. peruste_id: numeerinen id tai diaarinumero; osa_ids: osien "
        "numeerisia id:tä tai osan nimiä (tai yksiselitteisiä nimen osia)."), annotations=LUKU_ANNOTAATIOT)
    def coverage_report(peruste_id: int | str, osa_ids: list[int | str], tutkintonimike: Optional[str] = None,
                        osaamisala: Optional[str] = None) -> str:
        return _kutsu(index_path, queries.coverage_report, peruste_id, osa_ids,
                      tutkintonimike=tutkintonimike, osaamisala=osaamisala)

    @server.tool(name="diff_perusteet", description=(
        "Vertaa kahta perustetta: pariuttaa tutkinnon osat ja raportoi identtiset, muuttuneet, "
        "lisätyt, poistetut ja epävarmat parit. tutkinnon_osa rajaa vertailun osiin, joiden nimi "
        "sisältää annetun tekstin. Muuttuneet osat sivutetaan (muuttuneet_alku); jos truncated on true, "
        "hae loput muuttuneet_sivutus.seuraava_alku -arvolla. Kustakin osasta näkyy enintään "
        "rivit_per_osa (oletus 10) vaatimusta per luokka; todelliset määrät ovat *_lkm-kentissä. "
        "peruste_id_a ja peruste_id_b: numeerinen id tai diaarinumero."), annotations=LUKU_ANNOTAATIOT)
    def diff_perusteet(peruste_id_a: int | str, peruste_id_b: int | str, tutkinnon_osa: Optional[str] = None,
                       muuttuneet_alku: int = 0, rivit_per_osa: int = 10) -> str:
        return _kutsu(index_path, queries.diff_perusteet, peruste_id_a, peruste_id_b,
                      tutkinnon_osa=tutkinnon_osa, muuttuneet_alku=muuttuneet_alku,
                      rivit_per_osa=rivit_per_osa)

    return server
