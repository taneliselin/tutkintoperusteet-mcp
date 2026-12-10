"""ePerusteet-rajapinnan haku ja paikallinen raakadatavalimuisti (gzip-JSON + manifesti).

Haku on injektoitavissa: fetch(url) -> bytes. Oletus on urllib (vakiokirjasto).
"""
import gzip
import json
import os
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from . import __version__

BASE = "https://eperusteet.opintopolku.fi/eperusteet-service/api/external"
TYYPIT = {
    "perustutkinto": "koulutustyyppi_1",
    "ammattitutkinto": "koulutustyyppi_11",
    "erikoisammattitutkinto": "koulutustyyppi_12",
}
OLETUS_TYYPIT = tuple(TYYPIT)
UA = f"tutkintoperusteet-mcp/{__version__}"
MAX_YRITYKSIA = 4          # yritysta yhteensa; odotus 2, 4, 8 s
SIVUKOKO = 50
SIVU_VIIVE = 0.5           # viive listauksen sivujen valissa
MANIFEST = "manifest.json"


class FetchError(Exception):
    """Rajapinnan haku epaonnistui."""


def _fi(m):
    if not isinstance(m, dict):
        return ""
    return m.get("fi") or m.get("sv") or m.get("en") or ""


def _urllib_fetch(timeout):
    def fetch(url):
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read()
    return fetch


class Client:
    def __init__(self, raw_dir, delay=1.0, timeout=120, fetch=None, sleep=None):
        self.raw_dir = Path(raw_dir)
        self.delay = delay
        self.timeout = timeout
        self.fetch = fetch if fetch is not None else _urllib_fetch(timeout)
        self.sleep = sleep if sleep is not None else time.sleep


    def _get(self, url):
        """Hakee URL:n. Uudelleenyritys 5xx-virheissa ja verkkovirheissa (URLError, timeout, muu
        OSError); 4xx ja muut HTTP-virheet -> heti FetchError."""
        for yritys in range(1, MAX_YRITYKSIA + 1):
            try:
                return self.fetch(url)
            except urllib.error.HTTPError as e:
                if e.code >= 500 and yritys < MAX_YRITYKSIA:
                    self.sleep(2 ** yritys)
                    continue
                raise FetchError(f"HTTP {e.code} ({url})") from e
            except OSError as e:                     # URLError, TimeoutError, muu verkkovirhe
                if yritys < MAX_YRITYKSIA:
                    self.sleep(2 ** yritys)
                    continue
                raise FetchError(f"verkkovirhe ({url}): {e}") from e
        raise AssertionError("ei pitaisi paastä tanne")

    def _get_json(self, url):
        data = self._get(url)
        try:
            return json.loads(data)
        except ValueError as e:
            raise FetchError(f"virheellinen JSON ({url}): {e}") from e


    def list_perusteet(self, tyypit=OLETUS_TYYPIT, limit=0, poistuneet=False):
        tyypit = list(tyypit)
        for t in tyypit:
            if t not in TYYPIT:
                raise ValueError(f"tuntematon koulutustyyppi: {t}")
        out, seen = [], set()
        for t in tyypit:
            sivu = 0
            while True:
                url = (f"{BASE}/perusteet?koulutustyyppi={TYYPIT[t]}"
                       f"&sivu={sivu}&sivukoko={SIVUKOKO}")
                if poistuneet:
                    url += "&poistuneet=true"
                d = self._get_json(url)
                for x in d.get("data") or []:
                    if x["id"] in seen:
                        continue
                    seen.add(x["id"])
                    out.append({
                        "id": x["id"],
                        "diaarinumero": x.get("diaarinumero"),
                        "nimi": _fi(x.get("nimi")),
                        "koulutustyyppi": t,
                        "julkaistu": x.get("julkaistu"),
                    })
                    if limit and len(out) >= limit:
                        return out
                sivu += 1
                if sivu >= (d.get("sivuja") or 0):
                    break
                self.sleep(SIVU_VIIVE)
        return out


    def _lue_manifest(self):
        p = self.raw_dir / MANIFEST
        if not p.exists():
            return {}
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            return {}

    def _kirjoita_atomisesti(self, polku, kirjoita):
        self.raw_dir.mkdir(parents=True, exist_ok=True)
        tmp = polku.with_name(polku.name + ".tmp")
        kirjoita(tmp)
        os.replace(tmp, polku)

    def _kirjoita_manifest(self, manifest):
        def kirjoita(tmp):
            tmp.write_text(json.dumps(manifest, ensure_ascii=False, indent=1, sort_keys=True),
                           encoding="utf-8")
        self._kirjoita_atomisesti(self.raw_dir / MANIFEST, kirjoita)

    def _lue_gz(self, polku):
        with gzip.open(polku, "rb") as f:
            return json.loads(f.read())

    def fetch_peruste(self, entry, force=False):
        """Palauttaa (peruste, tila); tila = uusi | paivitetty | valimuisti."""
        pid = str(entry["id"])
        julkaistu = entry.get("julkaistu")
        polku = self.raw_dir / f"{pid}.json.gz"
        manifest = self._lue_manifest()
        m = manifest.get(pid)
        olemassa = m is not None and polku.exists()

        if olemassa and not force and m.get("julkaistu") == julkaistu:
            try:
                return self._lue_gz(polku), "valimuisti"
            except (OSError, EOFError, ValueError):
                pass                                  # rikkinainen tiedosto: haetaan uudelleen

        tila = "paivitetty" if olemassa else "uusi"
        data = self._get(f"{BASE}/peruste/{pid}")
        try:
            peruste = json.loads(data)
        except ValueError as e:
            raise FetchError(f"virheellinen JSON (peruste {pid}): {e}") from e

        def kirjoita_gz(tmp):
            with gzip.open(tmp, "wb") as f:
                f.write(data)
        self._kirjoita_atomisesti(polku, kirjoita_gz)

        manifest[pid] = {
            "diaarinumero": entry.get("diaarinumero"),
            "julkaistu": julkaistu,
            "haettu": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        self._kirjoita_manifest(manifest)
        self.sleep(self.delay)
        return peruste, tila

    def fetch_all(self, entries, force=False, on_progress=None):
        """Palauttaa (onnistuneet perusteet, virheet [(id, diaarinumero, viesti)])."""
        entries = list(entries)
        yhteensa = len(entries)
        ok, virheet = [], []
        for n, entry in enumerate(entries, 1):
            try:
                peruste, tila = self.fetch_peruste(entry, force=force)
            except FetchError as e:
                virheet.append((entry["id"], entry.get("diaarinumero"), str(e)))
                tila = f"virhe: {e}"
            else:
                ok.append(peruste)
            if on_progress is not None:
                on_progress(n, yhteensa, entry, tila)
        return ok, virheet
