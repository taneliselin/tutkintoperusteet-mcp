"""Perusteen rakennepuun jasennys: pakollisuus, osaamisala- ja nimikeryhmat, laajuudet.

Rakenne: suoritustavat[].rakenne on RakenneModuuli-puu. Lehdet (ei 'osat'-avainta)
viittaavat viitteeseen (_tutkinnonOsaViite). Sama osa voi esiintya usealla lehdella.
Rooli-arvot ovat datassa suomenkielisia: maaritelty, maarittelematon (ä), osaamisala,
tutkintonimike, vieras. Roolia ei validoida enumilla.
"""
from .text import fi


def _laajuus(node):
    l = ((node.get("muodostumisSaanto") or {}).get("laajuus")) or {}
    return l.get("minimi"), l.get("maksimi")


def _walk(node, ctx, depth, out):
    rooli = node.get("rooli")
    ctx = dict(ctx)
    if rooli == "osaamisala":
        o = node.get("osaamisala") or {}
        ctx["osaamisala"] = {"uri": o.get("osaamisalakoodiUri"),
                             "nimi": fi(o.get("nimi")) or fi(node.get("nimi"))}
    elif rooli == "tutkintonimike":
        t = node.get("tutkintonimike") or {}
        ctx["tutkintonimike"] = {"uri": t.get("uri"),
                                 "nimi": fi(t.get("nimi")) or fi(node.get("nimi"))}
    nimi = fi(node.get("nimi"))
    if nimi:
        ctx["ryhma"] = nimi
    if depth == 1:
        ctx["ylaryhma"] = nimi
        ctx["yhteinen"] = rooli == "vieras"
    for ch in node.get("osat") or []:
        if "osat" in ch:
            _walk(ch, ctx, depth + 1, out)
        else:
            out.append({
                "viite": str(ch.get("_tutkinnonOsaViite")),
                "pakollinen": bool(ch.get("pakollinen")),
                "osaamisala": ctx.get("osaamisala"),
                "tutkintonimike": ctx.get("tutkintonimike"),
                "ryhma": ctx.get("ryhma"),
                "ylaryhma": ctx.get("ylaryhma"),
                "yhteinen": bool(ctx.get("yhteinen")),
            })


def sijoitukset(peruste: dict) -> list[dict]:
    """Kaikki rakennepuun lehdet kontekstineen (viite, pakollisuus, osaamisala, nimike, ryhma)."""
    out: list[dict] = []
    for s in peruste.get("suoritustavat") or []:
        r = s.get("rakenne")
        if r:
            _walk(r, {}, 0, out)
    return out


def viitteet(peruste: dict) -> dict[str, dict]:
    """viite_id (str) -> {'laajuus', 'osa_id' (str)}."""
    m = {}
    for s in peruste.get("suoritustavat") or []:
        for v in s.get("tutkinnonOsaViitteet") or []:
            m[str(v["id"])] = {"laajuus": v.get("laajuus"), "osa_id": str(v.get("_tutkinnonOsa"))}
    return m


def laajuudet(peruste: dict) -> dict:
    """Juuren ja ylimman tason ryhmien laajuudet.

    laajuus_osp: juuren minimi. ammatilliset_osp / yhteiset_osp: None, jos rakenne ei jaa
    osia nain (esim. ammattitutkinnot).
    """
    juuri = None
    for s in peruste.get("suoritustavat") or []:
        if s.get("rakenne"):
            juuri = s["rakenne"]
            break
    if juuri is None:
        return {"laajuus_osp": None, "ammatilliset_osp": None, "yhteiset_osp": None, "ylaryhmat": []}
    ylaryhmat = []
    amm = yht = None
    for ch in juuri.get("osat") or []:
        if "osat" not in ch:
            continue
        mn, mx = _laajuus(ch)
        nimi = fi(ch.get("nimi"))
        ylaryhmat.append({"nimi": nimi, "rooli": ch.get("rooli"), "min": mn, "max": mx})
        if ch.get("rooli") == "vieras":
            yht = mn
        elif nimi.lower().startswith("ammatilliset"):
            amm = mn
    mn, _ = _laajuus(juuri)
    return {"laajuus_osp": mn, "ammatilliset_osp": amm, "yhteiset_osp": yht, "ylaryhmat": ylaryhmat}
