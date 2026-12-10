"""SQLite-indeksin kirjoitus. Rivi per (osa, sisalto) + FTS-rivi per osa.

Taulut:
  meta         avain-arvo (skeemaversio, ajoaika, lukumaarat)
  peruste      perusteen metatiedot (1 rivi / peruste)
  osa          uniikki osan sisalto, avain (osa_id, sisalto_hash); blob = JSON
  peruste_osa  (peruste, osa) -linkki; viitteen laajuus; ryhmat = JSON-lista sijoituksista
  osa_fts      FTS5 (contentless), rowid = osa.id
  peruste_fts  FTS5 (contentless), rowid = peruste.id; haku = nimi + tutkintonimikkeet + osaamisalat (casefold)
  diff_pari    esilasketut erotukset (peruste_a = vanha, peruste_b = uusi); raaka = JSON (_diff_raaka)
"""
import hashlib
import json
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from collections.abc import Iterable

from . import __version__
from .extract import asteikko_rivi, asteikot, compact_osa
from .queries import _diff_kaanna, _diff_raaka
from .structure import laajuudet, sijoitukset, viitteet
from .text import fi

SCHEMA_VERSION = 5

SCHEMA = """
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE peruste(
  id INTEGER PRIMARY KEY, diaarinumero TEXT, nimi TEXT, koulutustyyppi TEXT, toteutus TEXT,
  voimaan_ms INTEGER, voimassa_loppuu_ms INTEGER, siirtyma_loppuu_ms INTEGER,
  voimaan TEXT, voimassa_loppuu TEXT, siirtyma_loppuu TEXT,
  julkaisu_revisio INTEGER, aikaleima_ms INTEGER,
  laajuus_osp REAL, ammatilliset_osp REAL, yhteiset_osp REAL,
  korvattavat TEXT, koulutuskoodit TEXT, tutkintonimikkeet TEXT, osaamisalat TEXT,
  ylaryhmat TEXT, paatospvm TEXT
);
CREATE TABLE osa(
  id INTEGER PRIMARY KEY, osa_id INTEGER NOT NULL, sisalto_hash TEXT NOT NULL,
  koodi_uri TEXT, nimi TEXT, laajuus_osp REAL, vaatimuslahde TEXT, arviointilahde TEXT,
  blob TEXT NOT NULL, UNIQUE(osa_id, sisalto_hash)
);
CREATE TABLE peruste_osa(
  peruste_id INTEGER NOT NULL, osa_rowid INTEGER NOT NULL, viite_id INTEGER,
  laajuus_osp REAL, ryhmat TEXT NOT NULL, PRIMARY KEY(peruste_id, osa_rowid)
);
CREATE INDEX peruste_osa_osa ON peruste_osa(osa_rowid);
CREATE TABLE asteikko(id INTEGER PRIMARY KEY, nimi TEXT, kohde TEXT, tasot TEXT NOT NULL);
CREATE VIRTUAL TABLE osa_fts USING fts5(nimi, teksti, jatkot, content='', tokenize='unicode61 remove_diacritics 0');
CREATE VIRTUAL TABLE peruste_fts USING fts5(haku, content='', tokenize='unicode61 remove_diacritics 0');
CREATE TABLE diff_pari(peruste_a INTEGER, peruste_b INTEGER, raaka TEXT NOT NULL, PRIMARY KEY(peruste_a, peruste_b));
"""


def _pvm(ms):
    """epoch-ms -> 'YYYY-MM-DD' Suomen ajassa (None jos ei arvoa)."""
    if ms is None:
        return None
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("Europe/Helsinki")
    except Exception:                      # tzdata puuttuu: kiintea UTC+2
        tz = timezone(timedelta(hours=2))
    return datetime.fromtimestamp(ms / 1000, tz).date().isoformat()


def _hash(blob: dict) -> str:
    s = json.dumps(blob, ensure_ascii=False, sort_keys=True)
    return hashlib.sha1(s.encode("utf-8")).hexdigest()


def _jatkot(teksti: str) -> str:
    """Sanojen loppuosat (vahintaan 4 merkkia, sanoista joiden pituus >= 7) jalkiliiteindeksiin.

    Yhdyssanan keskelta tai lopusta loytyy hakusanalla, koska loppuosa on oma sanansa
    jatkot-sarakkeessa. Loppuosat, jotka ovat jo tekstin sanoja, jatetaan pois.
    """
    sanat = set(re.findall(r"\w+", teksti.casefold()))
    jatkot = set()
    for w in sanat:
        if len(w) >= 7:
            for i in range(1, len(w) - 3):
                jatkot.add(w[i:])
    return " ".join(sorted(jatkot - sanat))


def _fts_teksti(blob: dict) -> str:
    osat = [v["teksti"] for v in blob["vaatimukset"]]
    for a in blob["arviointi"]:
        osat.append(a["kohdealue"])
        osat.extend(a["kriteerit"])
    osat.append(blob.get("arviointi_teksti") or "")
    osat.append(blob.get("osoittamistavat") or "")
    osat.append(blob.get("tavoitteet") or "")
    osat.extend(blob.get("osa_alueet") or [])
    return "\n".join(x for x in osat if x)


def _j(x):
    return json.dumps(x, ensure_ascii=False)


def _raaka_teksti(raaka: dict) -> str:
    """diff_pari.raaka: kompakti, jarjestetty JSON (sama muoto kaikille riveille)."""
    return json.dumps(raaka, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _korvaus_parit(db) -> list:
    """(vanha, uusi) -parit: uuden perusteen korvattavat-listalla on vanhan diaarinumero (kirjainkoosta riippumatta)."""
    diaarit: dict[str, list] = {}
    for pid, dn in db.execute("SELECT id, diaarinumero FROM peruste"):
        if dn:
            diaarit.setdefault(dn.casefold(), []).append(pid)
    parit = set()
    for uusi, korvattavat in db.execute("SELECT id, korvattavat FROM peruste"):
        for d in json.loads(korvattavat or "[]"):
            if isinstance(d, str):
                for vanha in diaarit.get(d.casefold(), []):
                    if vanha != uusi:
                        parit.add((vanha, uusi))
    return sorted(parit)


def build_index(perusteet: Iterable[dict], out_path) -> dict:
    """Kirjoittaa indeksin tiedostoon out_path (ylikirjoittaa). Palauttaa tilastot."""
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    # Kirjoitus valiaikaistiedostoon ja vaihto vasta onnistuneen rakennuksen jalkeen.
    tmp = out.with_name(out.name + ".tmp")
    if tmp.exists():
        tmp.unlink()
    db = sqlite3.connect(str(tmp))
    db.execute("PRAGMA synchronous = OFF")        # tmp-tiedosto: kaatuneen ajon jaannos poistetaan
    db.execute("PRAGMA journal_mode = MEMORY")
    try:
        stats = _kirjoita(db, perusteet)
        db.commit()
    except BaseException:
        db.close()
        tmp.unlink(missing_ok=True)
        raise
    db.close()
    os.replace(tmp, out)
    return stats


def _kirjoita(db, perusteet) -> dict:
    db.executescript(SCHEMA)

    osa_rowid: dict[tuple[int, str], int] = {}
    asteikko_ids: set = set()
    n_peruste = n_pl = n_sij = n_ilman_sij = 0
    lahteet: dict[str, int] = {}
    arv_lahteet: dict[str, int] = {}

    for p in perusteet:
        n_peruste += 1
        lj = laajuudet(p)
        db.execute(
            "INSERT INTO peruste VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (p["id"], p.get("diaarinumero"), fi(p.get("nimi")), p.get("koulutustyyppi"),
             p.get("toteutus"),
             p.get("voimassaoloAlkaa"), p.get("voimassaoloLoppuu"), p.get("siirtymaPaattyy"),
             _pvm(p.get("voimassaoloAlkaa")), _pvm(p.get("voimassaoloLoppuu")),
             _pvm(p.get("siirtymaPaattyy")),
             p.get("julkaisuRevisio"), (p.get("globalVersion") or {}).get("aikaleima"),
             lj["laajuus_osp"], lj["ammatilliset_osp"], lj["yhteiset_osp"],
             _j(sorted(p.get("korvattavatDiaarinumerot") or [])),
             _j([k.get("koulutuskoodiArvo") for k in p.get("koulutukset") or []]),
             _j([{"uri": t.get("tutkintonimikeUri"), "nimi": fi(t.get("nimi"))}
                 for t in p.get("tutkintonimikkeet") or []]),
             _j([{"uri": o.get("uri"), "nimi": fi(o.get("nimi"))}
                 for o in p.get("osaamisalat") or []]),
             _j(lj["ylaryhmat"]), _pvm(p.get("paatospvm"))))

        haku = " ".join([fi(p.get("nimi")) or ""]
                        + [fi(t.get("nimi")) or "" for t in p.get("tutkintonimikkeet") or []]
                        + [fi(o.get("nimi")) or "" for o in p.get("osaamisalat") or []]).casefold()
        db.execute("INSERT INTO peruste_fts(rowid, haku) VALUES (?,?)", (p["id"], haku))

        vm = viitteet(p)
        sij_by_viite: dict[str, list] = {}
        for s in sijoitukset(p):
            sij_by_viite.setdefault(s["viite"], []).append(s)

        for o in p.get("tutkinnonOsat") or []:
            for a in asteikot(o):
                if a["id"] not in asteikko_ids:
                    r = asteikko_rivi(a)
                    db.execute("INSERT INTO asteikko VALUES (?,?,?,?)",
                               (r["id"], r["nimi"], r["kohde"], _j(r["tasot"])))
                    asteikko_ids.add(a["id"])
            blob = compact_osa(o)
            h = _hash(blob)
            key = (o["id"], h)
            rid = osa_rowid.get(key)
            if rid is None:
                cur = db.execute(
                    "INSERT INTO osa(osa_id, sisalto_hash, koodi_uri, nimi, laajuus_osp, "
                    "vaatimuslahde, arviointilahde, blob) VALUES (?,?,?,?,?,?,?,?)",
                    (o["id"], h, o.get("koodiUri"), blob["nimi"], o.get("laajuus"),
                     blob["vaatimuslahde"], blob["arviointilahde"], _j(blob)))
                rid = cur.lastrowid
                osa_rowid[key] = rid
                fts_t = _fts_teksti(blob)
                db.execute("INSERT INTO osa_fts(rowid, nimi, teksti, jatkot) VALUES (?,?,?,?)",
                           (rid, blob["nimi"], fts_t, _jatkot(blob["nimi"] + "\n" + fts_t)))
            viite_id = str(o.get("tutkinnonosaViiteId"))
            sij = sij_by_viite.get(viite_id, [])
            ryhmat = [{"osaamisala": s["osaamisala"], "tutkintonimike": s["tutkintonimike"],
                       "ryhma": s["ryhma"], "ylaryhma": s["ylaryhma"],
                       "yhteinen": s["yhteinen"], "pakollinen": s["pakollinen"]} for s in sij]
            n_sij += len(sij)
            if not sij:
                n_ilman_sij += 1
            v = vm.get(viite_id) or {}
            db.execute("INSERT INTO peruste_osa VALUES (?,?,?,?,?)",
                       (p["id"], rid, int(viite_id) if viite_id.isdigit() else None,
                        v.get("laajuus"), _j(ryhmat)))
            n_pl += 1
            lahteet[blob["vaatimuslahde"]] = lahteet.get(blob["vaatimuslahde"], 0) + 1
            arv_lahteet[blob["arviointilahde"]] = arv_lahteet.get(blob["arviointilahde"], 0) + 1

    # Esilasketut diffit: kaikki korvausparit (vanha, uusi). Lasketaan indeksin valmistuttua.
    db.row_factory = sqlite3.Row
    for a, b in _korvaus_parit(db):
        raaka = _diff_raaka(db, a, b)
        db.execute("INSERT OR IGNORE INTO diff_pari VALUES (?,?,?)", (a, b, _raaka_teksti(raaka)))
        # (b,a) johdetaan (a,b):sta vain, jos kaannos on sama kuin laskettuna (greedy-pariutus ei ole symmetrinen).
        kaanteinen = _diff_raaka(db, b, a)
        if _raaka_teksti(_diff_kaanna(raaka)) != _raaka_teksti(kaanteinen):
            db.execute("INSERT OR IGNORE INTO diff_pari VALUES (?,?,?)", (b, a, _raaka_teksti(kaanteinen)))

    n_osa = db.execute("SELECT COUNT(*) FROM osa").fetchone()[0]
    n_uniq_osa_id = db.execute("SELECT COUNT(DISTINCT osa_id) FROM osa").fetchone()[0]
    n_diff, diff_tavuja = db.execute(
        "SELECT COUNT(*), COALESCE(SUM(LENGTH(CAST(raaka AS BLOB))), 0) FROM diff_pari").fetchone()
    stats = {
        "perusteita": n_peruste, "peruste_osa_rivit": n_pl, "osa_rivit": n_osa,
        "uniikkeja_osa_id": n_uniq_osa_id, "sijoituksia": n_sij, "osia_ilman_sijoitusta": n_ilman_sij,
        "fts_rivit": n_osa, "asteikkoja": len(asteikko_ids),
        "vaatimuslahteet": lahteet, "arviointilahteet": arv_lahteet,
        "peruste_fts_rivit": n_peruste, "diff_parit": n_diff, "diff_pari_tavuja": diff_tavuja,
    }
    stats["rivit_yhteensa"] = (n_peruste + n_pl + n_osa + n_osa + len(asteikko_ids)
                               + n_peruste + n_diff)
    for k, v in (("schema_version", SCHEMA_VERSION), ("tool_version", __version__),
                 ("built_at", datetime.now(timezone.utc).isoformat(timespec="seconds")),
                 ("stats", _j(stats))):
        db.execute("INSERT INTO meta VALUES (?,?)", (k, str(v) if k != "stats" else v))
    return stats
