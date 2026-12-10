"""Kyselyt SQLite-indeksin paalle (MCP-tyokalujen logiikka, ilman MCP-riippuvuutta).

Kaikki funktiot ottavat ensimmaisena argumenttina sqlite3-yhteyden (open_index) ja
palauttavat JSON-yhteensopivia dict/list-rakenteita. Puuttuva peruste tai osa nostaa
NotFound-poikkeuksen.
"""
import hashlib
import json
import re
import sqlite3
from datetime import date
from difflib import SequenceMatcher
from pathlib import Path
from typing import Optional

KOULUTUSTYYPIT = {"perustutkinto": "koulutustyyppi_1",
                  "ammattitutkinto": "koulutustyyppi_11",
                  "erikoisammattitutkinto": "koulutustyyppi_12"}
_KT_NIMI = {v: k for k, v in KOULUTUSTYYPIT.items()}
MAX_LIMIT = 50


class NotFound(LookupError):
    pass


def open_index(path) -> sqlite3.Connection:
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    db = sqlite3.connect(uri, uri=True)
    db.row_factory = sqlite3.Row
    return db


def _tila(row, today: date) -> str:
    """tuleva | voimassa | siirtymaaika | poistunut (paivamaarista)."""
    alku, loppu, siirtyma = row["voimaan"], row["voimassa_loppuu"], row["siirtyma_loppuu"]
    t = today.isoformat()
    if alku and t < alku:
        return "tuleva"
    if not loppu or t <= loppu:
        return "voimassa"
    if siirtyma and t <= siirtyma:
        return "siirtymaaika"
    return "poistunut"


# Sivukoot. Ylitys kerrotaan `truncated`-kentalla, loput haetaan `seuraava_alku`-arvolla.
OLETUS_VAATIMUKSIA = 100       # get_tutkinnon_osa, vaatimukset / sivu
OLETUS_KRITEEREITA = 60        # get_arviointikriteerit, riveja / sivu
OLETUS_OSIA = 60               # list_tutkinnon_osat, osia / sivu
RYHMAT_MAX = 3                 # list_tutkinnon_osat, sijoituksia / osa
DIFF_RIVEJA_PER_OSA = 10       # diff_perusteet, vaatimuksia / luokka / osa
DIFF_BUDJETTI = 25000          # diff_perusteet, muuttuneiden osien merkkibudjetti / sivu
FIND_MAX_LIMIT = 50            # find_criteria, osia / sivu


def _sivu(alku, max_, ylaraja: int):
    alku = int(alku)
    max_ = int(max_)
    if alku < 0:
        raise ValueError("alku ei voi olla negatiivinen")
    if not 1 <= max_ <= ylaraja:
        raise ValueError(f"maksimi: 1...{ylaraja}")
    return alku, max_


def _sivuta(rivit: list, alku: int, max_: int):
    """-> (sivu, meta). meta: yhteensa, alku, palautettu, truncated, seuraava_alku."""
    sivu = rivit[alku:alku + max_]
    loppu = alku + len(sivu)
    trunc = loppu < len(rivit)
    return sivu, {"yhteensa": len(rivit), "alku": alku, "palautettu": len(sivu),
                  "truncated": trunc, "seuraava_alku": loppu if trunc else None}


def _runko(sana: str) -> str:
    """Kevyt suomen taivutuksen sieto: lyhyt sanan loppu pois (tekniikka ~ tekniikan)."""
    n = len(sana)
    if n >= 6:
        return sana[:-2]
    if n >= 4:
        return sana[:-1]
    return sana


def _sanat(teksti: str) -> list:
    return re.findall(r"\w+", (teksti or "").casefold())


LAHDE_URL = "https://eperusteet.opintopolku.fi/eperusteet-service/api/external/peruste/{id}"


def _lahdeviite(id_, nimi, diaarinumero, paatospvm, revisio) -> dict:
    """Alkuperaisen perusteen viite (tunniste, nimi, paatospaiva, versio, lahdelinkki) lainausta varten."""
    return {"peruste_id": id_, "nimi": nimi, "diaarinumero": diaarinumero, "paatospvm": paatospvm,
            "julkaisu_revisio": revisio, "url": LAHDE_URL.format(id=id_)}


def _summary(row, today: date) -> dict:
    return {
        "id": row["id"], "nimi": row["nimi"], "diaarinumero": row["diaarinumero"],
        "koulutustyyppi": _KT_NIMI.get(row["koulutustyyppi"], row["koulutustyyppi"]),
        "koulutuskoodit": json.loads(row["koulutuskoodit"] or "[]"),
        "voimaantulo": row["voimaan"], "voimassaoloLoppuu": row["voimassa_loppuu"],
        "siirtymaaikaLoppuu": row["siirtyma_loppuu"], "tila": _tila(row, today),
        "paatospvm": row["paatospvm"], "julkaisu_revisio": row["julkaisu_revisio"],
    }


def _nimihaku_fts(query: str) -> str:
    """Nimikysely FTS5-kyselyksi: jokaisen sanan runko prefiksina."""
    return " ".join(f'"{_runko(k)}"*' for k in _sanat(query))


# tila SQL:na; sama logiikka kuin _tila (testi: tests/test_esilasketut.py).
_TILA_SQL = ("CASE WHEN COALESCE(voimaan,'') <> '' AND :t < voimaan THEN 'tuleva' "
             "WHEN COALESCE(voimassa_loppuu,'') = '' OR :t <= voimassa_loppuu THEN 'voimassa' "
             "WHEN COALESCE(siirtyma_loppuu,'') <> '' AND :t <= siirtyma_loppuu THEN 'siirtymaaika' "
             "ELSE 'poistunut' END")


def search_perusteet(db, query: Optional[str] = None, diaarinumero: Optional[str] = None,
                     koulutustyyppi: Optional[str] = None, tila: str = "voimassa",
                     limit: int = 20, today: Optional[date] = None) -> dict:
    """Haku nimella (myos nimikkeet ja osaamisalat), diaarinumerolla tai koulutustyypilla.

    tila: 'voimassa' = voimassa, siirtymaaika ja tuleva; 'kaikki' = myos poistuneet.
    """
    if tila not in ("voimassa", "kaikki"):
        raise ValueError("tila: 'voimassa' tai 'kaikki'")
    if koulutustyyppi is not None and koulutustyyppi not in KOULUTUSTYYPIT:
        raise ValueError(f"koulutustyyppi: {sorted(KOULUTUSTYYPIT)}")
    today = today or date.today()
    limit = max(1, min(int(limit), MAX_LIMIT))
    q = query.strip() if query else None
    d = diaarinumero.casefold().strip() if diaarinumero else None
    ehdot, params = [], {"t": today.isoformat()}
    if koulutustyyppi:
        ehdot.append("koulutustyyppi = :kt")
        params["kt"] = KOULUTUSTYYPIT[koulutustyyppi]
    if q and _sanat(q):
        ehdot.append("id IN (SELECT rowid FROM peruste_fts WHERE peruste_fts MATCH :haku)")
        params["haku"] = _nimihaku_fts(q)
    if d:
        ehdot.append("instr(lower(diaarinumero), :dn) > 0")
        params["dn"] = d
    if tila == "voimassa":
        ehdot.append(f"({_TILA_SQL}) <> 'poistunut'")
    where = " AND ".join(ehdot) or "1"
    yhteensa = db.execute(f"SELECT COUNT(*) FROM peruste WHERE {where}", params).fetchone()[0]
    rivit = db.execute(f"SELECT * FROM peruste WHERE {where} "
                       "ORDER BY nimi COLLATE NOCASE, voimaan DESC, id LIMIT :raja",
                       {**params, "raja": limit}).fetchall()
    return {"perusteet": [_summary(r, today) for r in rivit], "yhteensa": yhteensa,
            "truncated": yhteensa > limit}


def _peruste_row(db, peruste_id: int):
    row = db.execute("SELECT * FROM peruste WHERE id=?", (peruste_id,)).fetchone()
    if row is None:
        raise NotFound(f"perustetta {peruste_id} ei loydy indeksista")
    return row


def _peruste_row_selvita(db, peruste: int | str, lisa: str = ""):
    """Perusteen rivi id:n tai diaarinumeron perusteella. lisa: lisasarake SELECTiin (alkaa pilkulla, alias p)."""
    if isinstance(peruste, int):
        row = db.execute(f"SELECT p.*{lisa} FROM peruste p WHERE p.id=?", (peruste,)).fetchone()
        if row is None:
            raise NotFound(f"perustetta {peruste} ei loydy indeksista")
        return row
    s = peruste.strip()
    if re.fullmatch(r"\d+", s):
        row = db.execute(f"SELECT p.*{lisa} FROM peruste p WHERE p.id=?", (int(s),)).fetchone()
        if row is None:
            raise NotFound(f"perustetta {int(s)} ei loydy indeksista")
        return row
    if not s:
        raise NotFound(f"perustetta '{peruste}' ei loydy (anna id tai diaarinumero, esim. OPH-6216-2025)")
    osuvat = db.execute(f"SELECT p.*{lisa} FROM peruste p WHERE p.diaarinumero = ? COLLATE NOCASE "
                        "ORDER BY p.id", (s,)).fetchall()
    if len(osuvat) == 1:
        return osuvat[0]
    if len(osuvat) > 1:
        raise ValueError(f"diaarinumero '{peruste}' on useammalla perusteella (id: "
                         f"{', '.join(str(r['id']) for r in osuvat)}); anna peruste id:na")
    raise NotFound(f"perustetta '{peruste}' ei loydy (anna id tai diaarinumero, esim. OPH-6216-2025)")


def resolve_peruste(db, peruste: int | str) -> int:
    """Perusteen tunniste: id (int tai numeromerkkijono) tai diaarinumero (kirjainkoosta riippumaton)."""
    if isinstance(peruste, int):
        return peruste
    s = peruste.strip()
    if re.fullmatch(r"\d+", s):
        return int(s)
    return _peruste_row_selvita(db, peruste)["id"]


def resolve_osa(db, peruste_id: int, osa: int | str, nimet: list | None = None) -> int:
    """Osan tunniste: osa_id tai nimi (tasmallinen, sitten nimen osa).

    nimet: valmiiksi haetut (osa_id, nimi)-parit (jarjestys nimi COLLATE NOCASE), jolloin kyselya ei tehda.
    """
    if isinstance(osa, int):
        return osa
    s = osa.strip()
    if re.fullmatch(r"\d+", s):
        return int(s)

    def norm(t) -> str:
        return " ".join((t or "").casefold().split())

    hakusana = norm(s)
    rivit = []
    if hakusana and nimet is not None:
        rivit = [{"osa_id": i, "nimi": n} for i, n in nimet]
    elif hakusana:
        rivit = db.execute(
            "SELECT o.osa_id, o.nimi FROM peruste_osa po JOIN osa o ON o.id = po.osa_rowid "
            "WHERE po.peruste_id=? ORDER BY o.nimi COLLATE NOCASE", (peruste_id,)).fetchall()
    tarkat = [r["osa_id"] for r in rivit if norm(r["nimi"]) == hakusana]
    if len(tarkat) == 1:
        return tarkat[0]
    osuvat = [r for r in rivit if hakusana in norm(r["nimi"])]
    if len(osuvat) == 1:
        return osuvat[0]["osa_id"]
    if not osuvat:
        raise NotFound(f"osaa '{osa}' ei loydy perusteesta {peruste_id}")
    ehdokkaat = ", ".join(f"{r['nimi']} ({r['osa_id']})" for r in osuvat[:10])
    lisaa = f" ja {len(osuvat) - 10} muuta" if len(osuvat) > 10 else ""
    raise ValueError(f"osa '{osa}' on monitulkintainen, tarkenna nimi tai anna osa_id. "
                     f"Ehdokkaat: {ehdokkaat}{lisaa}")


def get_peruste(db, peruste_id: int | str, today: Optional[date] = None) -> dict:
    row = _peruste_row_selvita(db, peruste_id, lisa=", (SELECT COUNT(*) FROM peruste_osa WHERE peruste_id = p.id) AS osat_lkm")
    today = today or date.today()
    n = row["osat_lkm"]
    d = _summary(row, today)
    d.update({
        "tutkintonimikkeet": [{"koodi": t["uri"], "nimi": t["nimi"]}
                              for t in json.loads(row["tutkintonimikkeet"] or "[]")],
        "osaamisalat": [{"koodi": o["uri"], "nimi": o["nimi"]}
                        for o in json.loads(row["osaamisalat"] or "[]")],
        "laajuus_osp": row["laajuus_osp"], "ammatilliset_osp": row["ammatilliset_osp"],
        "yhteiset_osp": row["yhteiset_osp"], "tutkinnon_osat_lkm": n,
        "korvattavat_diaarinumerot": json.loads(row["korvattavat"] or "[]"),
        "ylaryhmat": json.loads(row["ylaryhmat"] or "[]"), "lahde_url": LAHDE_URL.format(id=row["id"]),
    })
    return d


def _match(entry, arg: Optional[str]) -> bool:
    """entry = {'uri','nimi'} tai None; arg = koodi-URI tai nimen osa."""
    if arg is None:
        return True
    if not entry:
        return False
    a = arg.casefold().strip()
    return (entry.get("uri") or "").casefold() == a or a in (entry.get("nimi") or "").casefold()


def _sijoitussuodatin(kaikki_sijoitukset: list, tutkintonimike: Optional[str], osaamisala: Optional[str]):
    """Ehto f(sijoitus) -> bool: koskeeko sijoitus annettua nimiketta / osaamisalaa.

    Nimikkeelle kuuluvat sen oma ryhma sekä nimikkeettomat sijoitukset, jotka ovat nimikkeen
    osaamisalassa tai eivat kuulu mihinkaan osaamisalaan. Osaamisalalle: sen ryhma tai ei osaamisalaa.
    """
    nimikkeen_osaamisalat = None
    if tutkintonimike is not None:
        nimikkeen_osaamisalat = {(s.get("osaamisala") or {}).get("uri") for s in kaikki_sijoitukset
                                 if _match(s.get("tutkintonimike"), tutkintonimike)}

    def ehto(s: dict) -> bool:
        if tutkintonimike is not None:
            if s.get("tutkintonimike"):
                if not _match(s.get("tutkintonimike"), tutkintonimike):
                    return False
            elif not nimikkeen_osaamisalat:
                return False
            elif s.get("osaamisala") and s["osaamisala"].get("uri") not in nimikkeen_osaamisalat:
                return False
        if osaamisala is not None and s.get("osaamisala") and not _match(s.get("osaamisala"), osaamisala):
            return False
        return True
    return ehto


def _ryhma_out(r: dict) -> dict:
    return {"osaamisala": (r.get("osaamisala") or {}).get("nimi"),
            "tutkintonimike": (r.get("tutkintonimike") or {}).get("nimi"),
            "ryhma": r.get("ryhma"), "pakollinen": r.get("pakollinen")}


def list_tutkinnon_osat(db, peruste_id: int | str, tutkintonimike: Optional[str] = None,
                        osaamisala: Optional[str] = None, pakollisuus: Optional[str] = None,
                        alku: int = 0, max_osia: int = OLETUS_OSIA, laaja: bool = False) -> dict:
    """Perusteen osat ryhmittain. laaja=True lisaa koodi_uri, viite_id ja ryhmat (enintaan 3 sijoitusta).

    tutkintonimike / osaamisala: koodi-URI tai nimen osa (ks. _sijoitussuodatin).
    pakollisuus: 'pakollinen' = vahintaan yksi pakollinen sijoitus rajauksen jalkeen; 'valinnainen' = ei yhtaan.
    Sivutus: alku + max_osia (enintaan 200).
    """
    peruste_id = resolve_peruste(db, peruste_id)
    alku, max_osia = _sivu(alku, max_osia, 200)
    if pakollisuus not in (None, "pakollinen", "valinnainen"):
        raise ValueError("pakollisuus: 'pakollinen' tai 'valinnainen'")
    rows = db.execute(
        "SELECT po.viite_id, po.laajuus_osp, po.ryhmat, o.osa_id, o.koodi_uri, o.nimi, "
        "o.laajuus_osp AS osa_laajuus, p.nimi AS p_nimi, p.diaarinumero AS p_diaarinumero, "
        "p.paatospvm AS p_paatospvm, p.julkaisu_revisio AS p_revisio FROM peruste_osa po "
        "JOIN osa o ON o.id = po.osa_rowid JOIN peruste p ON p.id = po.peruste_id "
        "WHERE po.peruste_id=? ORDER BY o.nimi COLLATE NOCASE", (peruste_id,)).fetchall()
    if rows:
        lahde = _osa_lahdeviite(rows[0], peruste_id)
    else:
        p = _peruste_row(db, peruste_id)  # NotFound, jos perustetta ei ole
        lahde = _lahdeviite(p["id"], p["nimi"], p["diaarinumero"], p["paatospvm"], p["julkaisu_revisio"])
    kaikki = [json.loads(r["ryhmat"]) for r in rows]
    ehto = _sijoitussuodatin([s for sij in kaikki for s in sij], tutkintonimike, osaamisala)
    out = []
    for r, sij in zip(rows, kaikki, strict=True):
        sij = [s for s in sij if ehto(s)]
        if (tutkintonimike or osaamisala) and not sij:
            continue
        pak = any(s.get("pakollinen") for s in sij) if sij else None
        if pakollisuus == "pakollinen" and not pak:
            continue
        if pakollisuus == "valinnainen" and pak:
            continue
        rivi = {
            "osa_id": r["osa_id"], "nimi": r["nimi"],
            "laajuus_osp": r["laajuus_osp"] if r["laajuus_osp"] is not None else r["osa_laajuus"],
            "pakollinen": pak, "tyyppi": "yhteinen" if any(s.get("yhteinen") for s in sij) else "ammatillinen",
            "ryhmat_yhteensa": len(sij),
        }
        if laaja:
            rivi.update({"koodi_uri": r["koodi_uri"], "viite_id": r["viite_id"],
                         "ryhmat": [_ryhma_out(s) for s in sij[:RYHMAT_MAX]]})
        out.append(rivi)
    sivu, meta = _sivuta(out, alku, max_osia)
    return {"osat": sivu, "lkm": len(out), **{k: meta[k] for k in ("alku", "palautettu", "truncated", "seuraava_alku")},
            "lahdeviite": lahde}


def _osa_row(db, peruste_id: int, osa_id: int):
    r = db.execute(
        "SELECT po.viite_id, po.laajuus_osp, po.ryhmat, o.*, p.nimi AS p_nimi, p.diaarinumero AS p_diaarinumero, "
        "p.paatospvm AS p_paatospvm, p.julkaisu_revisio AS p_revisio FROM peruste_osa po "
        "JOIN osa o ON o.id = po.osa_rowid JOIN peruste p ON p.id = po.peruste_id "
        "WHERE po.peruste_id=? AND o.osa_id=?",
        (peruste_id, osa_id)).fetchone()
    if r is None:
        raise NotFound(f"osaa {osa_id} ei loydy perusteesta {peruste_id}")
    return r


def _johdettu_id(koodi_uri, osa_id, teksti: str) -> str:
    h = hashlib.sha1(f"{koodi_uri or osa_id}|{teksti}".encode()).hexdigest()
    return "h_" + h[:16]


SISALLOT = {"vaatimukset", "arviointi", "osoittamistavat", "osa_alueet", "ryhmat", "kriteerit"}
OLETUS_SISALLOT = SISALLOT - {"kriteerit"}


def _osa_lahdeviite(r, peruste_id: int) -> dict:
    return _lahdeviite(peruste_id, r["p_nimi"], r["p_diaarinumero"], r["p_paatospvm"], r["p_revisio"])


def get_tutkinnon_osa(db, peruste_id: int | str, osa_id: int | str, sisalla: Optional[list] = None,
                      vaatimukset_alku: int = 0, vaatimukset_max: int = OLETUS_VAATIMUKSIA,
                      taso: Optional[str] = None) -> dict:
    """Osan sisalto. sisalla rajaa osiin (oletus kaikki paitsi kriteerit); kriteerit tulevat mukaan,
    kun sisalla sisaltaa 'kriteerit' tai taso on annettu (enintaan 60 rivia).

    Vaatimukset ovat ryhmittain: [{"ryhma", "kohdat": [{"id"?, "teksti"}]}]; id vain koodillisilla.
    Sivutus: vaatimukset_alku + vaatimukset_max (enintaan 500), tiedot kentassa `vaatimukset_sivutus`.
    """
    peruste_id = resolve_peruste(db, peruste_id)
    osa_id = resolve_osa(db, peruste_id, osa_id)
    vaatimukset_alku, vaatimukset_max = _sivu(vaatimukset_alku, vaatimukset_max, 500)
    if sisalla is not None:
        puuttuu = set(sisalla) - SISALLOT
        if puuttuu:
            raise ValueError(f"tuntemattomia sisalla-arvoja: {sorted(puuttuu)}; sallitut: {sorted(SISALLOT)}")
    r = _osa_row(db, peruste_id, osa_id)
    blob = json.loads(r["blob"])
    sij = json.loads(r["ryhmat"])
    want = set(OLETUS_SISALLOT) if sisalla is None else set(sisalla)
    if taso is not None:
        want.add("kriteerit")
    res = {"osa_id": r["osa_id"], "viite_id": r["viite_id"], "koodi_uri": r["koodi_uri"],
           "nimi": r["nimi"],
           "laajuus_osp": r["laajuus_osp"] if r["laajuus_osp"] is not None else blob.get("laajuus"),
           "pakollinen": any(s.get("pakollinen") for s in sij) if sij else None}
    if "ryhmat" in want:
        res["ryhmat"] = [_ryhma_out(s) for s in sij]
    if "vaatimukset" in want:
        res["vaatimuslahde"] = blob["vaatimuslahde"]
        sivu, meta = _sivuta(blob["vaatimukset"], vaatimukset_alku, vaatimukset_max)
        ryhmat = []
        for v in sivu:
            kohta = {"id": v["id"], "teksti": v["teksti"]} if v.get("id") else {"teksti": v["teksti"]}
            if ryhmat and ryhmat[-1]["ryhma"] == v.get("ryhma"):
                ryhmat[-1]["kohdat"].append(kohta)
            else:
                ryhmat.append({"ryhma": v.get("ryhma"), "kohdat": [kohta]})
        res["vaatimukset"] = ryhmat
        res["vaatimukset_sivutus"] = meta
        res["truncated"] = meta["truncated"]
        if meta["truncated"]:
            res["huomio"] = (f"Vaatimuksia {meta['palautettu']}/{meta['yhteensa']}; "
                             f"hae loput vaatimukset_alku={meta['seuraava_alku']}.")
    if "arviointi" in want:
        res["arviointi"] = {"lahde": blob["arviointilahde"], "asteikko_idt": blob.get("asteikko_ids", [])}
    if "osoittamistavat" in want:
        res["ammattitaidon_osoittamistavat"] = blob.get("osoittamistavat") or None
        if blob.get("tavoitteet"):
            res["tavoitteet"] = blob["tavoitteet"]
    if "osa_alueet" in want:
        res["osa_alueet"] = blob.get("osa_alueet", [])
    if "kriteerit" in want:
        k = _kriteerit(db, r, blob, taso, 0, OLETUS_KRITEEREITA)
        res["kriteerit"] = {a: b for a, b in k.items() if a not in ("osa_id", "osa_nimi")}
    res["lahdeviite"] = _osa_lahdeviite(r, peruste_id)
    return res


_HUOMIO = {
    "osa": "Osakohtaiset kriteerit.",
    "geneerinen": "Kriteerit ovat asteikkokohtaisia eivatka osakohtaisia; samat kaikille taman asteikon osille.",
    "osa-alue": "Kriteerit ovat osa-alueiden yhteisen asteikon kriteereita, eivatka osakohtaisia.",
    "lisatiedot": "Arviointi on vapaata tekstia kentassa arviointi.lisatiedot, ei kriteerilistaa.",
    "ei": "Osalla ei ole arviointitietoa indeksissa.",
}


def _taso_match(koodi, nimi: str, taso: str) -> bool:
    t = taso.casefold().strip()
    n = (nimi or "").casefold()
    return str(koodi) == t or n == t or n.startswith(t) or t in n.split()


def get_arviointikriteerit(db, peruste_id: int | str, osa_id: int | str, taso: Optional[str] = None,
                           alku: int = 0, max_rivit: int = OLETUS_KRITEEREITA) -> dict:
    """Osan arviointikriteerit litteana listana. taso: koodi ("4") tai otsikko ("Hyva 4").

    Sivutus: alku + max_rivit (enintaan 300); `lkm` on rajauksen jalkeinen kokonaismaara.
    """
    peruste_id = resolve_peruste(db, peruste_id)
    osa_id = resolve_osa(db, peruste_id, osa_id)
    alku, max_rivit = _sivu(alku, max_rivit, 300)
    r = _osa_row(db, peruste_id, osa_id)
    res = _kriteerit(db, r, json.loads(r["blob"]), taso, alku, max_rivit)
    res["lahdeviite"] = _osa_lahdeviite(r, peruste_id)
    return res


def _asteikot(db, ids: list) -> dict:
    """Asteikot id:n mukaan yhdella kyselylla (puuttuvat jatetaan pois)."""
    uniikit = list(dict.fromkeys(ids))
    if not uniikit:
        return {}
    rivit = db.execute(f"SELECT * FROM asteikko WHERE id IN ({','.join('?' * len(uniikit))})",
                       uniikit).fetchall()
    return {a["id"]: a for a in rivit}


def _kriteerit(db, r, blob: dict, taso: Optional[str], alku: int, max_rivit: int) -> dict:
    """get_arviointikriteerit-runko (r = osa-rivi, blob = sen jasennetty blob; sivutus jo tarkistettu)."""
    lahde = blob["arviointilahde"]
    rivit = []
    if lahde == "osa":
        for a in blob["arviointi"]:
            for k in a["kriteerit"]:
                rivit.append({"lahde": "osa", "asteikko_nimi": None, "kohdealue": a["kohdealue"],
                              "kohde": a.get("kohde") or None, "taso_koodi": None,
                              "taso_nimi": a["taso"], "teksti": k, "osa_nimi": r["nimi"]})
    elif lahde in ("geneerinen", "osa-alue"):
        asteikot = _asteikot(db, blob.get("asteikko_ids", []))
        for aid in blob.get("asteikko_ids", []):
            a = asteikot.get(aid)
            if a is None:
                continue
            for t in json.loads(a["tasot"]):
                for k in t["kriteerit"]:
                    rivit.append({"lahde": lahde, "asteikko_nimi": a["nimi"], "kohdealue": None,
                                  "kohde": a["kohde"] or None, "taso_koodi": t["koodi"],
                                  "taso_nimi": t["nimi"], "teksti": k, "osa_nimi": r["nimi"]})
    elif lahde == "lisatiedot":
        rivit.append({"lahde": "lisatiedot", "asteikko_nimi": None, "kohdealue": None, "kohde": None,
                      "taso_koodi": None, "taso_nimi": None, "teksti": blob.get("arviointi_teksti", ""),
                      "osa_nimi": r["nimi"]})
    huomio = _HUOMIO.get(lahde, "")
    if taso is not None:
        suodatettu = [x for x in rivit if _taso_match(x["taso_koodi"], x["taso_nimi"], taso)]
        if not suodatettu and rivit:
            saatavilla = sorted({(x["taso_koodi"], x["taso_nimi"]) for x in rivit}, key=lambda z: (str(z[0]), str(z[1])))
            huomio += f" Tasoa '{taso}' ei loytynyt. Saatavilla: {[s[1] or s[0] for s in saatavilla]}."
        rivit = suodatettu
    sivu, meta = _sivuta(rivit, alku, max_rivit)
    if meta["truncated"]:
        huomio += f" Rivit {meta['alku']}-{meta['alku'] + meta['palautettu'] - 1} / {meta['yhteensa']}; hae loput alku={meta['seuraava_alku']}."
    # Kentat, joilla on sama arvo kaikilla riveilla, nostetaan ylatasolle.
    yhteiset = {}
    for k in ("asteikko_nimi", "kohde", "kohdealue", "taso_nimi", "taso_koodi"):
        arvot = {x[k] for x in rivit}
        if len(arvot) == 1 and rivit:
            yhteiset[k] = next(iter(arvot))
    kentat = ("kohdealue", "kohde", "asteikko_nimi", "taso_koodi", "taso_nimi", "teksti")
    sivu = [{k: x[k] for k in kentat if k not in yhteiset and x[k] is not None} for x in sivu]
    return {"osa_id": r["osa_id"], "osa_nimi": r["nimi"], "lahde": lahde,
            **{k: v for k, v in yhteiset.items() if v is not None},
            "kriteerit": sivu, "lkm": len(rivit), "palautettu": meta["palautettu"],
            "alku": meta["alku"], "truncated": meta["truncated"], "seuraava_alku": meta["seuraava_alku"],
            "huomio": huomio.strip()}



def _hakusanat(query: str) -> list:
    """Kyselyn sanat; 1-2 merkin sanat ohitetaan, jos pidempiakin on. Samat sanat hakuun ja pisteytykseen."""
    toks = _sanat(query)
    if not toks:
        raise ValueError("kysely on tyhja")
    pitkat = [t for t in toks if len(t) > 2]
    return pitkat or toks


JATKO_MIN_RUNKO = 5   # jalkiliitteita (yhdyssanan keskelta/lopusta) kaytetaan vain tata pidemmilla rungoilla


def _fts_kysely(query: str) -> str:
    """FTS5-kysely: jokainen sana etuliitehakuna. Rungot >= JATKO_MIN_RUNKO haetaan myos sarakkeesta
    `jatkot` (yhdyssanojen loppuosat); lyhyemmat vain nimesta ja tekstista (muuten osumia sattuisi yhdyssanojen sisalta)."""
    termit = []
    for t in _hakusanat(query):
        r = _runko(t)
        termit.append(f'("{r}"*)' if len(r) >= JATKO_MIN_RUNKO else f'({{nimi teksti}} : "{r}"*)')
    return " AND ".join(termit)


def _pisteet(teksti: str, stemit: list) -> int:
    sanat = _sanat(teksti)
    return sum(1 for s in stemit
               if any(w.startswith(s) or (len(s) >= JATKO_MIN_RUNKO and len(w) >= 7 and s in w[1:])
                      for w in sanat))


def _katkelma(teksti: str, stemit: list, max_pit: int = 300) -> str:
    """Pitka teksti -> lause(et), joissa osumat; muuten alku."""
    if len(teksti) <= max_pit:
        return teksti
    lauseet = re.split(r"(?<=[.!?])\s+", teksti)
    paras = max(lauseet, key=lambda l: _pisteet(l, stemit))
    return (paras if _pisteet(paras, stemit) else teksti)[:max_pit]


def _otteet(blob: dict, stemit: list, max_otteita: int = 5) -> list:
    ehdokkaat = []
    for v in blob.get("vaatimukset", []):
        ehdokkaat.append({"tyyppi": "vaatimus", "vaatimus_id": v.get("id") or _johdettu_id(
            blob.get("koodiUri"), blob["osa_id"], v["teksti"]), "kohde": v.get("ryhma"),
            "taso": None, "teksti": v["teksti"]})
    for a in blob.get("arviointi", []):
        for k in a["kriteerit"]:
            ehdokkaat.append({"tyyppi": "kriteeri", "vaatimus_id": None, "kohde": a["kohdealue"],
                              "taso": a["taso"], "teksti": k})
    for avain, tyyppi in (("arviointi_teksti", "arviointi"), ("osoittamistavat", "osoittamistapa"),
                          ("tavoitteet", "tavoite")):
        if blob.get(avain):
            ehdokkaat.append({"tyyppi": tyyppi, "vaatimus_id": None, "kohde": None, "taso": None,
                              "teksti": blob[avain]})
    pisteytetty = [(_pisteet(e["teksti"], stemit), i, e) for i, e in enumerate(ehdokkaat)]
    osuvat = sorted((x for x in pisteytetty if x[0] > 0), key=lambda x: (-x[0], x[1]))[:max_otteita]
    out = []
    for _, _, e in osuvat:
        e = dict(e)
        e["teksti"] = _katkelma(e["teksti"], stemit)
        out.append(e)
    return out


OLETUS_FIND_OSIA = 20
OTTEITA_PER_OSA = 3


def find_criteria(db, query: str, peruste_id: Optional[int | str] = None,
                  koulutustyyppi: Optional[str] = None, limit: int = OLETUS_FIND_OSIA,
                  alku: int = 0, otteita_per_osa: int = OTTEITA_PER_OSA) -> dict:
    """Tekstihaku osien vaatimuksiin ja kriteereihin (FTS5). Palauttaa osat rankkausjarjestyksessa,
    kustakin enintaan `otteita_per_osa` otetta ja enintaan 10 perustetta (`perusteita_yhteensa`).
    limit = osia sivulla (enintaan 50). Yleisten asteikkojen kriteereita ei indeksoida.
    """
    if koulutustyyppi is not None and koulutustyyppi not in KOULUTUSTYYPIT:
        raise ValueError(f"koulutustyyppi: {sorted(KOULUTUSTYYPIT)}")
    if peruste_id is not None:
        peruste_id = resolve_peruste(db, peruste_id)
    limit = max(1, min(int(limit), FIND_MAX_LIMIT))
    alku = int(alku)
    if alku < 0:
        raise ValueError("alku ei voi olla negatiivinen")
    otteita_per_osa = int(otteita_per_osa)
    if not 1 <= otteita_per_osa <= 10:
        raise ValueError("otteita_per_osa: 1...10")
    fts = _fts_kysely(query)
    stemit = [_runko(t) for t in _hakusanat(query)]
    # Rajaus FTS-kyselyn sisalla, jotta osumat eivat katoa FTS:n tulosrajaan.
    ehto, args, pehto, pargs = "", [fts], "", []
    if peruste_id is not None:
        pehto += " AND p.id=?"
        pargs.append(peruste_id)
    if koulutustyyppi:
        pehto += " AND p.koulutustyyppi=?"
        pargs.append(KOULUTUSTYYPIT[koulutustyyppi])
    if pehto:
        ehto = (" AND rowid IN (SELECT po.osa_rowid FROM peruste_osa po JOIN peruste p "
                f"ON p.id = po.peruste_id WHERE 1=1{pehto})")
        args += pargs
        ehto_f = (" AND osa_fts.rowid IN (SELECT po.osa_rowid FROM peruste_osa po JOIN peruste p "
                  f"ON p.id = po.peruste_id WHERE 1=1{pehto})")
    else:
        ehto_f = ""
    try:
        osa_lkm = db.execute(f"SELECT COUNT(*) FROM osa_fts WHERE osa_fts MATCH ?{ehto}", args).fetchone()[0]
        osumat = db.execute(
            "SELECT o.id AS rid, o.osa_id, o.nimi, o.blob FROM osa_fts JOIN osa o ON o.id = osa_fts.rowid "
            f"WHERE osa_fts MATCH ?{ehto_f} ORDER BY osa_fts.rank LIMIT ? OFFSET ?",
            args + [limit, alku]).fetchall()
    except sqlite3.OperationalError as e:
        raise ValueError(f"virheellinen hakukysely: {e}") from e
    perus = {}
    if osumat:
        ids = [h["rid"] for h in osumat]
        for p in db.execute(
                "SELECT po.osa_rowid, p.id, p.nimi, p.diaarinumero, p.paatospvm FROM peruste_osa po "
                "JOIN peruste p ON p.id = po.peruste_id "
                f"WHERE po.osa_rowid IN ({','.join('?' * len(ids))}){pehto} ORDER BY p.voimaan DESC",
                ids + pargs).fetchall():
            perus.setdefault(p["osa_rowid"], []).append(p)
    osat = []
    for h in osumat:
        perusteet = perus.get(h["rid"], [])
        blob = json.loads(h["blob"])
        otteet = _otteet(blob, stemit, otteita_per_osa) or [{"tyyppi": "osa", "teksti": h["nimi"]}]
        osat.append({
            "osa_id": h["osa_id"], "osa_nimi": h["nimi"],
            "perusteet": [{"id": p["id"], "nimi": p["nimi"], "diaarinumero": p["diaarinumero"], "paatospvm": p["paatospvm"]}
                          for p in perusteet[:10]],
            "perusteita_yhteensa": len(perusteet),
            "otteet": [{k: v for k, v in e.items() if v is not None} for e in otteet],
        })
    loppu = alku + len(osat)
    trunc = loppu < osa_lkm
    return {"osat": osat, "osa_lkm": osa_lkm, "alku": alku, "palautettu": len(osat),
            "truncated": trunc, "seuraava_alku": loppu if trunc else None, "lahde_url_malli": LAHDE_URL,
            "huomio": (f"Kustakin osasta enintaan {otteita_per_osa} parasta kohtaa; "
                       "osan koko sisalto: get_tutkinnon_osa.")}



def _osat_perusteessa(db, peruste_id: int) -> list:
    """Perusteen osat yhtena listana (viitteen laajuus, aggregoitu pakollisuus, sijoitukset)."""
    rows = db.execute(
        "SELECT po.osa_rowid, po.laajuus_osp AS viite_laajuus, po.ryhmat, o.osa_id, o.koodi_uri, o.nimi, "
        "o.laajuus_osp AS osa_laajuus, o.sisalto_hash FROM peruste_osa po JOIN osa o ON o.id=po.osa_rowid "
        "WHERE po.peruste_id=? ORDER BY o.nimi COLLATE NOCASE", (peruste_id,)).fetchall()
    out = []
    for r in rows:
        sij = json.loads(r["ryhmat"])
        out.append({
            "osa_rowid": r["osa_rowid"], "osa_id": r["osa_id"], "koodi_uri": r["koodi_uri"], "nimi": r["nimi"],
            "laajuus_osp": r["viite_laajuus"] if r["viite_laajuus"] is not None else r["osa_laajuus"],
            "pakollinen": any(s.get("pakollinen") for s in sij) if sij else None,
            "tyyppi": "yhteinen" if any(s.get("yhteinen") for s in sij) else "ammatillinen",
            "hash": r["sisalto_hash"], "sijoitukset": sij})
    return out


def _osa_yhteenveto(o: dict) -> dict:
    return {k: o[k] for k in ("osa_id", "koodi_uri", "nimi", "laajuus_osp", "pakollinen", "tyyppi")}


def coverage_report(db, peruste_id: int | str, osa_ids: list, tutkintonimike: Optional[str] = None,
                    osaamisala: Optional[str] = None) -> dict:
    """Kuinka suuren osan tutkinnosta annetut osat kattavat (suhteet 0...1, ei prosentteja).

    osuus_ammatillisista = ammatillisten osp / perusteen ammatilliset_osp (None, jos jakoa ei ole);
    osuus_tutkinnosta = kaikkien osp / laajuus_osp. kattamattomat = pakolliset ammatilliset osat, joita
    osa_ids ei sisalla; tutkintonimike / osaamisala rajaavat pakollisuuden (kuten list_tutkinnon_osat).
    """
    peruste_id = resolve_peruste(db, peruste_id)
    osat = _osat_perusteessa(db, peruste_id)
    nimet = [(o["osa_id"], o["nimi"]) for o in osat]
    tunnistetut = []
    for x in osa_ids:
        try:
            tunnistetut.append(resolve_osa(db, peruste_id, x, nimet=nimet))
        except NotFound:
            tunnistetut.append(x)  # tuntematon: sailyy alkuperaisena, menee tuntemattomat-listaan
    osa_ids = tunnistetut
    p = _peruste_row(db, peruste_id)
    by_id = {o["osa_id"]: o for o in osat}
    pyydetyt = list(dict.fromkeys(osa_ids))  # int-muunnos poistettu: tuntemattomat voivat olla merkkijonoja
    loydetyt = [by_id[i] for i in pyydetyt if i in by_id]
    tuntemattomat = [i for i in pyydetyt if i not in by_id]
    amm = sum(o["laajuus_osp"] or 0 for o in loydetyt if o["tyyppi"] == "ammatillinen")
    yht = sum(o["laajuus_osp"] or 0 for o in loydetyt if o["tyyppi"] == "yhteinen")
    kaikki = amm + yht
    amm_raja = p["ammatilliset_osp"]
    ehto = _sijoitussuodatin([s for o in osat for s in o["sijoitukset"]], tutkintonimike, osaamisala)
    kattamattomat = []
    for o in osat:
        if o["tyyppi"] != "ammatillinen" or o["osa_id"] in pyydetyt:
            continue
        pak = [s for s in o["sijoitukset"] if ehto(s) and s.get("pakollinen")]
        if not pak:
            continue
        k = _osa_yhteenveto(o)
        k["pakollinen"] = True
        k["pakollinen_nimikkeille"] = sorted({(s.get("tutkintonimike") or {}).get("nimi") or "kaikki"
                                              for s in pak})
        kattamattomat.append(k)
    huomio = []
    if tutkintonimike is None and osaamisala is None:
        huomio.append("kattamattomat sisaltaa kaikkien tutkintonimikkeiden pakolliset osat; "
                      "rajaa tutkintonimike- tai osaamisala-parametrilla.")
    if amm_raja is None:
        huomio.append("Perusteella ei ole jakoa ammatillisiin ja yhteisiin osiin; osuus_ammatillisista on None.")
    else:
        huomio.append(f"Nimittaja {amm_raja:g} osp on ammatillisten osien vahimmaislaajuus rakenteesta, ei osien summa.")
    huomio.append("Sama osa voi kuulua usealle osaamisalalle tai nimikkeelle; tarkista, etta osat kuuluvat samaan suoritukseen.")
    if tuntemattomat:
        huomio.append(f"Osia ei loytynyt perusteesta: {tuntemattomat}.")
    return {
        "peruste_id": peruste_id,
        "osat": [_osa_yhteenveto(o) for o in loydetyt],
        "osp_yhteensa": kaikki, "osp_ammatilliset": amm, "osp_yhteiset": yht,
        "ammatilliset_osp_perusteessa": amm_raja, "laajuus_osp_perusteessa": p["laajuus_osp"],
        "osuus_ammatillisista": (amm / amm_raja) if amm_raja else None,
        "osuus_tutkinnosta": (kaikki / p["laajuus_osp"]) if p["laajuus_osp"] else None,
        "kattamattomat": kattamattomat, "tuntemattomat": tuntemattomat, "huomio": " ".join(huomio),
        "lahdeviite": _lahdeviite(p["id"], p["nimi"], p["diaarinumero"], p["paatospvm"], p["julkaisu_revisio"]),
    }



def _norm(s: str) -> str:
    return " ".join((s or "").casefold().split())


def _samank_vahintaan(a: str, b: str, kynnys: float) -> float:
    """Samankaltaisuus (SequenceMatcher.ratio) tai 0.0 nopeasti, jos kynnys ei voi toteutua (quick_ratio on ratio():n ylaraja)."""
    from difflib import SequenceMatcher
    sm = SequenceMatcher(None, _norm(a), _norm(b))
    if sm.real_quick_ratio() < kynnys or sm.quick_ratio() < kynnys:
        return 0.0
    r = sm.ratio()
    return r if r >= kynnys else 0.0


KYNNYS_SUMEA = 0.85      # sama laajuus + sumea nimi
KYNNYS_SUMEA_YLI = 0.90  # sumea nimi ilman laajuusehtoa
KYNNYS_EPAVARMA = 0.60   # tata alempi: ei ehdokasta


def _pareita(A: list, B: list, kayt_a: set, kayt_b: set, avain, tapa: str, paret: list):
    """Pariutus tasmallisella avaimella (avain(osa) -> hashable tai None)."""
    idx = {}
    for j, b in enumerate(B):
        if j in kayt_b:
            continue
        k = avain(b)
        if k is not None:
            idx.setdefault(k, []).append(j)
    for i, a in enumerate(A):
        if i in kayt_a:
            continue
        k = avain(a)
        if k is None or k not in idx:
            continue
        while idx[k] and idx[k][0] in kayt_b:
            idx[k].pop(0)
        if idx[k]:
            j = idx[k].pop(0)
            paret.append((i, j, tapa, 1.0))
            kayt_a.add(i)
            kayt_b.add(j)


def _pareita_sumea(A, B, kayt_a, kayt_b, paret, tapa, kynnys, laajuus_sama):
    ehd = []
    for i, a in enumerate(A):
        if i in kayt_a:
            continue
        for j, b in enumerate(B):
            if j in kayt_b:
                continue
            if laajuus_sama and a["laajuus_osp"] != b["laajuus_osp"]:
                continue
            r = _samank_vahintaan(a["nimi"], b["nimi"], kynnys)
            if r >= kynnys:
                ehd.append((r, i, j))
    for r, i, j in sorted(ehd, reverse=True):
        if i in kayt_a or j in kayt_b:
            continue
        paret.append((i, j, tapa, round(r, 3)))
        kayt_a.add(i)
        kayt_b.add(j)


def _vaat_avain(v: dict) -> str:
    return v.get("id") or _norm(v["teksti"])


def _vaat_erot(ba: dict, bb: dict) -> dict:
    va = {_vaat_avain(v): v for v in ba["vaatimukset"]}
    vb = {_vaat_avain(v): v for v in bb["vaatimukset"]}
    # koodilliset: sama koodi, eri teksti = muokattu
    muokatut = []
    for k in va.keys() & vb.keys():
        if va[k].get("id") and _norm(va[k]["teksti"]) != _norm(vb[k]["teksti"]):
            muokatut.append((va[k]["teksti"], vb[k]["teksti"]))
    # Joukkojen jarjestys riippuu hajautuksesta: jarjestetaan, jotta tulos on deterministinen.
    poistetut = sorted(va[k]["teksti"] for k in va.keys() - vb.keys())
    lisatyt = sorted(vb[k]["teksti"] for k in vb.keys() - va.keys())
    ehdokkaat = []
    # Ulompi silmukka on seq2 (lisatty), jolloin SequenceMatcher rakentaa sen indeksin kerran.
    norm_p = [_norm(pt) for pt in poistetut]
    sm = SequenceMatcher(None)
    for j, lt in enumerate(lisatyt):
        nl = _norm(lt)
        sm.set_seq2(nl)
        for i, np_ in enumerate(norm_p):
            lp, ll = len(np_), len(nl)
            if lp + ll and 2.0 * min(lp, ll) / (lp + ll) < 0.75:
                continue
            sm.set_seq1(np_)
            if sm.quick_ratio() < 0.75:
                continue
            r = sm.ratio()
            if r >= 0.75:
                ehdokkaat.append((-r, i, j))
    ehdokkaat.sort()
    kayt_p, kayt_l = set(), set()
    for _, i, j in ehdokkaat:
        if i in kayt_p or j in kayt_l:
            continue
        kayt_p.add(i)
        kayt_l.add(j)
        muokatut.append((poistetut[i], lisatyt[j]))
    poistetut = [t for i, t in enumerate(poistetut) if i not in kayt_p]
    lisatyt = [t for j, t in enumerate(lisatyt) if j not in kayt_l]
    return {"lisatyt": lisatyt, "poistetut": poistetut, "muokatut": sorted(muokatut)}


def _osa_blobit(db, ids: list) -> dict:
    """osa-rivien blobit (osa_rowid -> merkkijono) kyselyilla, enintaan 500 id:tta kerralla."""
    blobit = {}
    for k in range(0, len(ids), 500):
        pala = ids[k:k + 500]
        for oid, blob in db.execute(f"SELECT id, blob FROM osa WHERE id IN ({','.join('?' * len(pala))})", pala):
            blobit[oid] = blob
    return blobit


def _osa_diff(blobit: dict, a: dict, b: dict) -> dict:
    ba = json.loads(blobit[a["osa_rowid"]])
    bb = json.loads(blobit[b["osa_rowid"]])
    e = _vaat_erot(ba, bb)
    muut = []
    kr_a = {k for x in ba["arviointi"] for k in x["kriteerit"]}
    kr_b = {k for x in bb["arviointi"] for k in x["kriteerit"]}
    if ba["arviointilahde"] != bb["arviointilahde"] or kr_a != kr_b or ba.get("asteikko_ids") != bb.get("asteikko_ids") \
            or ba.get("arviointi_teksti") != bb.get("arviointi_teksti"):
        muut.append("arviointi")
    if ba.get("osoittamistavat") != bb.get("osoittamistavat"):
        muut.append("osoittamistavat")
    if ba.get("osa_alueet") != bb.get("osa_alueet"):
        muut.append("osa_alueet")
    if ba.get("tavoitteet") != bb.get("tavoitteet"):
        muut.append("tavoitteet")
    return {
        "nimi_a": a["nimi"], "nimi_b": b["nimi"], "osa_id_a": a["osa_id"], "osa_id_b": b["osa_id"],
        "laajuus_muutos": [a["laajuus_osp"], b["laajuus_osp"]] if a["laajuus_osp"] != b["laajuus_osp"] else None,
        "pakollisuus_muutos": [a["pakollinen"], b["pakollinen"]] if a["pakollinen"] != b["pakollinen"] else None,
        "vaatimukset_lisatyt": e["lisatyt"], "vaatimukset_poistetut": e["poistetut"],
        "vaatimukset_muokatut": [list(x) for x in e["muokatut"]],
        "muut_muutokset": muut,
    }


def _diff_sivu(muuttuneet: list, alku: int, rivit_per_osa: int):
    """Muuttuneiden osien sivu merkkibudjetilla; vaatimuslistat katkaistaan, maarat *_lkm-kenttiin."""
    pelkistetyt = []
    for d in muuttuneet:
        d = dict(d)
        for k in ("vaatimukset_lisatyt", "vaatimukset_poistetut", "vaatimukset_muokatut"):
            d[k + "_lkm"] = len(d[k])
            d[k] = d[k][:rivit_per_osa]
        pelkistetyt.append(d)
    sivu, kaytetty = [], 0
    for d in pelkistetyt[alku:]:
        koko = len(json.dumps(d, ensure_ascii=False))
        if sivu and kaytetty + koko > DIFF_BUDJETTI:
            break
        sivu.append(d)
        kaytetty += koko
    loppu = alku + len(sivu)
    trunc = loppu < len(pelkistetyt)
    return sivu, {"yhteensa": len(pelkistetyt), "alku": alku, "palautettu": len(sivu),
                  "truncated": trunc, "seuraava_alku": loppu if trunc else None}


def _diff_raaka(db, peruste_id_a: int, peruste_id_b: int) -> dict:
    """Suodattamaton ja sivuttamaton erotus: pariutetut osat (identtisilla identtinen=true, diff=null),
    lisatyt, poistetut ja epavarmat. Esilasketaan indeksiin; varapolkuna laskenta."""
    A, B = _osat_perusteessa(db, peruste_id_a), _osat_perusteessa(db, peruste_id_b)
    ka, kb, paret = set(), set(), []
    _pareita(A, B, ka, kb, lambda o: o["osa_id"], "id", paret)
    _pareita(A, B, ka, kb, lambda o: o["koodi_uri"] or None, "koodiUri", paret)
    _pareita(A, B, ka, kb, lambda o: _norm(o["nimi"]) or None, "nimi", paret)
    _pareita_sumea(A, B, ka, kb, paret, "laajuus+sumea_nimi", KYNNYS_SUMEA, True)
    _pareita_sumea(A, B, ka, kb, paret, "sumea_nimi", KYNNYS_SUMEA_YLI, False)
    # epavarmat: parhaat ehdokkaat jaljelle jaaneista
    epavarmat = []
    jaljella_a = [i for i in range(len(A)) if i not in ka]
    jaljella_b = [j for j in range(len(B)) if j not in kb]
    kaytetty_b = set()
    for i in jaljella_a:
        paras = max(((_samank_vahintaan(A[i]["nimi"], B[j]["nimi"], KYNNYS_EPAVARMA), j)
                     for j in jaljella_b if j not in kaytetty_b), default=(0, None))
        if paras[1] is not None and paras[0] >= KYNNYS_EPAVARMA:
            kaytetty_b.add(paras[1])
            epavarmat.append((i, paras[1], round(paras[0], 3)))

    tarvittavat = {x for i, j, _t, _r in paret if A[i]["osa_rowid"] != B[j]["osa_rowid"]
                   for x in (A[i]["osa_rowid"], B[j]["osa_rowid"])}
    blobit = _osa_blobit(db, sorted(tarvittavat))
    parit = []
    for i, j, tapa, r in paret:
        a, b = A[i], B[j]
        ident = a["osa_rowid"] == b["osa_rowid"]
        d = None
        if not ident:
            d = _osa_diff(blobit, a, b)
            d["tapa"] = tapa
            d["samankaltaisuus"] = r
            # sisalto, laajuus ja pakollisuus samat -> pidetaan muuttumattomana (vain tiiviste eri, esim. lisakentta)
            if not (d["laajuus_muutos"] or d["pakollisuus_muutos"] or d["vaatimukset_lisatyt"] or d["vaatimukset_poistetut"]
                    or d["vaatimukset_muokatut"] or d["muut_muutokset"]):
                d["muut_muutokset"] = ["sisaltotiiviste (ei havaittua sisaltoeroa)"]
        parit.append({"a": {"osa_id": a["osa_id"], "nimi": a["nimi"]},
                      "b": {"osa_id": b["osa_id"], "nimi": b["nimi"]},
                      "tapa": tapa, "samankaltaisuus": r, "identtinen": ident, "diff": d})
    return {
        "parit": parit,
        "lisatyt": [_osa_yhteenveto(B[j]) for j in range(len(B)) if j not in kb],
        "poistetut": [_osa_yhteenveto(A[i]) for i in range(len(A)) if i not in ka],
        "epavarmat": [{"a": {"osa_id": A[i]["osa_id"], "nimi": A[i]["nimi"]},
                       "b": {"osa_id": B[j]["osa_id"], "nimi": B[j]["nimi"]},
                       "samankaltaisuus": r} for i, j, r in epavarmat],
    }


def _diff_kaanna(r: dict) -> dict:
    """Raaka-erotus (a,b) -> (b,a): lisatyt ja poistetut vaihtuvat, muokatut kaannetaan."""
    def kaanna_d(d):
        if d is None:
            return None
        d = dict(d)
        d["nimi_a"], d["nimi_b"] = d["nimi_b"], d["nimi_a"]
        d["osa_id_a"], d["osa_id_b"] = d["osa_id_b"], d["osa_id_a"]
        if d["laajuus_muutos"] is not None:
            d["laajuus_muutos"] = list(reversed(d["laajuus_muutos"]))
        if d["pakollisuus_muutos"] is not None:
            d["pakollisuus_muutos"] = list(reversed(d["pakollisuus_muutos"]))
        d["vaatimukset_lisatyt"], d["vaatimukset_poistetut"] = d["vaatimukset_poistetut"], d["vaatimukset_lisatyt"]
        d["vaatimukset_muokatut"] = sorted([y, x] for x, y in d["vaatimukset_muokatut"])
        return d

    return {
        "parit": [{"a": p["b"], "b": p["a"], "tapa": p["tapa"], "samankaltaisuus": p["samankaltaisuus"],
                   "identtinen": p["identtinen"], "diff": kaanna_d(p["diff"])} for p in r["parit"]],
        "lisatyt": r["poistetut"],
        "poistetut": r["lisatyt"],
        "epavarmat": [{"a": e["b"], "b": e["a"], "samankaltaisuus": e["samankaltaisuus"]}
                      for e in r["epavarmat"]],
    }


def _diff_muotoile(raaka: dict, ra, rb, tutkinnon_osa: Optional[str] = None, muuttuneet_alku: int = 0,
                   rivit_per_osa: int = DIFF_RIVEJA_PER_OSA, today: Optional[date] = None) -> dict:
    """Raakaerotuksesta vastaus: tutkinnon_osa-suodatus, yhteenveto, sivutus. ra/rb: peruste-rivit."""
    today = today or date.today()

    def sopii(*nimet):
        if not tutkinnon_osa:
            return True
        t = tutkinnon_osa.casefold().strip()
        return any(t in (n or "").casefold() for n in nimet)

    taysm: dict = {}
    identtiset, muuttuneet = [], []
    for p in raaka["parit"]:
        if not sopii(p["a"]["nimi"], p["b"]["nimi"]):
            continue
        taysm[p["tapa"]] = taysm.get(p["tapa"], 0) + 1
        if p["identtinen"]:
            identtiset.append({"nimi": p["a"]["nimi"], "osa_id": p["a"]["osa_id"], "tapa": p["tapa"]})
        else:
            muuttuneet.append(dict(p["diff"]))
    muuttuneet, mu_meta = _diff_sivu(muuttuneet, muuttuneet_alku, rivit_per_osa)
    poistetut = [o for o in raaka["poistetut"] if sopii(o["nimi"])]
    lisatyt = [o for o in raaka["lisatyt"] if sopii(o["nimi"])]
    ep = [e for e in raaka["epavarmat"] if sopii(e["a"]["nimi"], e["b"]["nimi"])]
    return {
        "peruste_a": _summary(ra, today), "peruste_b": _summary(rb, today),
        "yhteenveto": {"identtisia": len(identtiset), "muuttuneita": mu_meta["yhteensa"],
                       "lisattyja": len(lisatyt), "poistettuja": len(poistetut), "epavarmoja_pareja": len(ep),
                       "pariutustavat": taysm},
        "identtiset_osat": identtiset if tutkinnon_osa else [],
        "muuttuneet_osat": muuttuneet, "muuttuneet_sivutus": mu_meta,
        "truncated": mu_meta["truncated"],
        "lisatyt_osat": lisatyt, "poistetut_osat": poistetut,
        "epavarmat_parit": ep,
        "huomio": "Epavarmat parit tulee tarkistaa kasin; ne ovat myos mukana lisatyissa/poistetuissa.",
    }


def _hae_raaka(db, a: int, b: int):
    """-> (raaka, lahde). Esilaskettu (a,b) tai kaanteinen (b,a) yhdella kyselylla; muuten laskenta."""
    rivit = {(r["peruste_a"], r["peruste_b"]): r["raaka"] for r in db.execute(
        "SELECT peruste_a, peruste_b, raaka FROM diff_pari WHERE (peruste_a=? AND peruste_b=?) "
        "OR (peruste_a=? AND peruste_b=?)", (a, b, b, a))}
    if (a, b) in rivit:
        return json.loads(rivit[(a, b)]), "esilaskettu"
    if (b, a) in rivit:
        return _diff_kaanna(json.loads(rivit[(b, a)])), "kaanteinen"
    return _diff_raaka(db, a, b), "laskettu"


def diff_perusteet(db, peruste_id_a: int | str, peruste_id_b: int | str, tutkinnon_osa: Optional[str] = None,
                   muuttuneet_alku: int = 0, rivit_per_osa: int = DIFF_RIVEJA_PER_OSA,
                   today: Optional[date] = None) -> dict:
    """Kahden perusteen erotus. Osat pariutetaan osa-id:n, koodi-URI:n, nimen, laajuuden ja sumean nimen mukaan.

    Epavarmat parit (sumea nimi alle kynnyksen, yli 0,60) raportoidaan erikseen eika pariuteta.
    Muuttuneet osat sivutetaan merkkibudjetilla; kustakin enintaan `rivit_per_osa` vaatimusta
    per luokka, todelliset maarat `*_lkm`-kentissa. `lahde` = esilaskettu | kaanteinen | laskettu.
    """
    peruste_id_a = resolve_peruste(db, peruste_id_a)
    peruste_id_b = resolve_peruste(db, peruste_id_b)
    muuttuneet_alku, rivit_per_osa = _sivu(muuttuneet_alku, rivit_per_osa, 200)
    today = today or date.today()
    idt = list(dict.fromkeys((peruste_id_a, peruste_id_b)))
    perusteet = {r["id"]: r for r in db.execute(
        f"SELECT * FROM peruste WHERE id IN ({','.join('?' * len(idt))})", idt).fetchall()}
    for pid in (peruste_id_a, peruste_id_b):
        if pid not in perusteet:
            raise NotFound(f"perustetta {pid} ei loydy indeksista")
    raaka, lahde = _hae_raaka(db, peruste_id_a, peruste_id_b)
    out = _diff_muotoile(raaka, perusteet[peruste_id_a], perusteet[peruste_id_b], tutkinnon_osa,
                         muuttuneet_alku, rivit_per_osa, today)
    out["lahde"] = lahde
    return out
