"""Komentorivi: build-index [--fetch], fetch ja serve.

  python -m tutkintoperusteet_mcp fetch --raw DIR [--tyypit a,b] [--limit N] [--delay S] [--poistuneet] [--force]
  python -m tutkintoperusteet_mcp build-index --raw DIR --out FILE [--fetch ...] [--salli-puutteet]
"""
import argparse
import gzip
import json
import sys
from collections import Counter
from pathlib import Path

from .client import OLETUS_TYYPIT, TYYPIT, Client, FetchError
from .index import build_index


def _lue_perusteet(tiedostot):
    for f in tiedostot:
        with gzip.open(f, "rt", encoding="utf-8") as fh:
            yield json.load(fh)


def _tulosta_stats(stats):
    for avain, arvo in stats.items():
        if isinstance(arvo, dict):
            arvo = json.dumps(arvo, ensure_ascii=False, sort_keys=True)
        print(f"{avain}: {arvo}")
    print(json.dumps(stats, ensure_ascii=False))


def _valitse_tyypit(args):
    tyypit = [t.strip() for t in args.tyypit.split(",") if t.strip()]
    virheelliset = [t for t in tyypit if t not in TYYPIT]
    if not tyypit or virheelliset:
        print("virhe: --tyypit: sallitut arvot ovat " + ", ".join(TYYPIT)
              + (f" (virheelliset: {', '.join(virheelliset)})" if virheelliset else ""),
              file=sys.stderr)
        return None
    return tyypit


class _Seuranta:
    """Tulostaa rivin per peruste ja laskee tilat yhteenvetoa varten."""

    def __init__(self):
        self.laskuri = Counter()

    def __call__(self, n, yhteensa, entry, tila):
        virhe = tila.startswith("virhe: ")
        self.laskuri["virheita" if virhe else tila] += 1
        rivi = (f"[{n}/{yhteensa}] {entry['id']} {entry.get('diaarinumero') or '-'} "
                f"{entry.get('nimi') or ''} ({tila})")
        print(rivi, file=sys.stderr if virhe else sys.stdout, flush=True)

    def yhteenveto(self):
        c = self.laskuri
        print(f"yhteenveto: uusia={c['uusi']} paivitettyja={c['paivitetty']} "
              f"valimuistista={c['valimuisti']} virheita={c['virheita']}")


def _listaa(client, args):
    """Palauttaa listauksen tai None (virhe tulostettu)."""
    tyypit = _valitse_tyypit(args)
    if tyypit is None:
        return None
    try:
        lista = client.list_perusteet(tyypit, limit=args.limit or 0,
                                      poistuneet=args.poistuneet)
    except FetchError as e:
        print(f"virhe: listaus epaonnistui: {e}", file=sys.stderr)
        return None
    if not lista:
        print("virhe: listaus oli tyhja (ei perusteita valituilla tyypeilla)", file=sys.stderr)
        return None
    return lista


def _fetch_cmd(args, fetch=None, sleep=None) -> int:
    client = Client(args.raw, delay=args.delay, fetch=fetch, sleep=sleep)
    lista = _listaa(client, args)
    if lista is None:
        return 1
    seuranta = _Seuranta()
    _, virheet = client.fetch_all(lista, force=args.force, on_progress=seuranta)
    seuranta.yhteenveto()
    return 1 if virheet else 0


def _build_fetched(args, fetch, sleep) -> int:
    client = Client(args.raw, delay=args.delay, fetch=fetch, sleep=sleep)
    lista = _listaa(client, args)
    if lista is None:
        return 1
    seuranta = _Seuranta()
    perusteet, virheet = client.fetch_all(lista, force=args.force, on_progress=seuranta)
    seuranta.yhteenveto()
    if virheet:
        if not args.salli_puutteet:
            print(f"virhe: {len(virheet)} perustetta epaonnistui, indeksia ei rakennettu "
                  f"(ohita puutteet: --salli-puutteet)", file=sys.stderr)
            return 1
        print(f"varoitus: {len(virheet)} perustetta jatettiin indeksin ulkopuolelle",
              file=sys.stderr)
    if not perusteet:
        print("virhe: ei onnistuneita perusteita, indeksia ei rakennettu", file=sys.stderr)
        return 1
    _tulosta_stats(build_index(perusteet, args.out))
    return 0


def _build_index_cmd(args, fetch=None, sleep=None) -> int:
    if args.fetch:
        return _build_fetched(args, fetch, sleep)

    raw = Path(args.raw)
    if not raw.is_dir():
        print(f"virhe: hakemistoa ei loydy: {raw}", file=sys.stderr)
        return 1
    tiedostot = sorted(raw.glob("*.json.gz"))
    if args.limit is not None:
        tiedostot = tiedostot[:args.limit]
    if not tiedostot:
        print(f"virhe: ei *.json.gz -tiedostoja hakemistossa: {raw}", file=sys.stderr)
        return 1
    _tulosta_stats(build_index(_lue_perusteet(tiedostot), args.out))
    return 0


def _serve_cmd(args, fetch=None, sleep=None) -> int:
    from .server import create_server, default_index_path

    index = Path(args.index) if args.index else default_index_path()
    try:
        server = create_server(index)
    except (FileNotFoundError, ValueError) as e:
        print(f"virhe: {e}", file=sys.stderr)
        return 1
    server.run()
    return 0


def _lisaa_haku_valinnat(p):
    p.add_argument("--tyypit", default=",".join(OLETUS_TYYPIT),
                   help="pilkuilla erotettuna: " + ", ".join(TYYPIT))
    p.add_argument("--delay", type=float, default=1.0, help="viive perusteiden hakujen valilla (s)")
    p.add_argument("--poistuneet", action="store_true", help="hae myos poistuneet perusteet")
    p.add_argument("--force", action="store_true", help="hae kaikki uudelleen valimuistista huolimatta")


def main(argv=None, fetch=None, sleep=None) -> int:
    parser = argparse.ArgumentParser(prog="tutkintoperusteet_mcp")
    sub = parser.add_subparsers(dest="komento", required=True)

    fe = sub.add_parser("fetch", help="hae/paivita perusteet raakavalimuistiin")
    fe.add_argument("--raw", required=True, help="valimuistihakemisto")
    fe.add_argument("--limit", type=int, default=0, help="rajaa perusteiden maara (0 = kaikki)")
    _lisaa_haku_valinnat(fe)
    fe.set_defaults(func=_fetch_cmd)

    bi = sub.add_parser("build-index", help="rakenna SQLite-indeksi raakadatasta")
    bi.add_argument("--raw", required=True, help="hakemisto, jossa *.json.gz -perusteet")
    bi.add_argument("--out", required=True, help="tulostiedoston polku")
    bi.add_argument("--limit", type=int, default=None,
                    help="rajaa tiedostojen maara (ilman --fetch) tai perusteiden maara (--fetch)")
    bi.add_argument("--fetch", action="store_true",
                    help="hae ensin perusteet valimuistiin ja rakenna indeksi niista")
    bi.add_argument("--salli-puutteet", action="store_true",
                    help="--fetch: rakenna indeksi onnistuneista, vaikka osa haoista epaonnistui")
    _lisaa_haku_valinnat(bi)
    bi.set_defaults(func=_build_index_cmd)

    sv = sub.add_parser("serve", help="käynnistä MCP-palvelin (stdio)")
    sv.add_argument("--index", default=None,
                    help="SQLite-indeksin polku (oletus: TUTKINTOPERUSTEET_INDEX tai $XDG_CACHE_HOME/tutkintoperusteet-mcp/tutkintoperusteet.sqlite)")
    sv.set_defaults(func=_serve_cmd)

    args = parser.parse_args(argv)
    return args.func(args, fetch, sleep)
