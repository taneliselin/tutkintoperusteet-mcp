"""Tutkinnon osan sisallon poiminta (vaatimukset, arviointi) lahde kerrallaan.

Vaatimukset: ensimmainen lahde, josta tulee sisaltoa, voittaa. Arviointi: osan oma, sitten geneerinen.
"""
import re

from .text import fi, strip_html

VAAT_JARJESTYS = ["av2019", "lista", "osa_alueet", "html", "html_p",
                  "arviointi_kohdealue", "tavoitteet", "arviointi_lisatiedot"]


def v_av2019(o):
    a = o.get("ammattitaitovaatimukset2019") or {}
    out = []
    for v in a.get("vaatimukset") or []:
        out.append({"id": (v.get("koodi") or {}).get("uri"), "teksti": fi(v.get("vaatimus"))})
    for k in a.get("kohdealueet") or []:
        for v in k.get("vaatimukset") or []:
            out.append({"id": (v.get("koodi") or {}).get("uri"),
                        "ryhma": fi(k.get("kuvaus")), "teksti": fi(v.get("vaatimus"))})
    return [x for x in out if x["teksti"]]


def v_lista(o):
    """Vain jos vaatimuksenKohteet on oikeasti taytetty (tyhja lista ei laske)."""
    out = []
    for kd in o.get("ammattitaitovaatimuksetLista") or []:
        for kohde in kd.get("vaatimuksenKohteet") or []:
            for v in kohde.get("vaatimukset") or []:
                t = fi(v.get("selite"))
                if t:
                    out.append({"id": v.get("ammattitaitovaatimusKoodi"),
                                "ryhma": fi(kohde.get("otsikko")) or fi(kd.get("otsikko")),
                                "teksti": t})
    return out


def v_osa_alueet(o):
    """Yhteiset osat: sisalto osa-alueissa. Ylatason HTML ('Opiskelija') ohitetaan."""
    out = []
    for oa in o.get("osaAlueet") or []:
        nimi = fi(oa.get("nimi"))
        for key in ("pakollisetOsaamistavoitteet", "valinnaisetOsaamistavoitteet"):
            t = ((oa.get(key) or {}).get("tavoitteet")) or {}
            for v in t.get("vaatimukset") or []:
                out.append({"id": (v.get("koodi") or {}).get("uri"), "ryhma": nimi,
                            "teksti": fi(v.get("vaatimus"))})
            for k in t.get("kohdealueet") or []:
                for v in k.get("vaatimukset") or []:
                    kuv = fi(k.get("kuvaus"))
                    out.append({"id": (v.get("koodi") or {}).get("uri"),
                                "ryhma": nimi + (" / " + kuv if kuv else ""),
                                "teksti": fi(v.get("vaatimus"))})
    return [x for x in out if x["teksti"]]


def _html_vaat(o) -> str:
    h = o.get("ammattitaitovaatimukset")
    return fi(h) if isinstance(h, dict) else ""


def v_html(o):
    # Pilkotaan <li>-avauksista: sisakkaisen listan (<ul><li>) kohdat sailyvat omina riveinaan.
    osat = re.split(r"<li\b[^>]*>", _html_vaat(o), flags=re.I)[1:]
    out = []
    for p in osat:
        teksti = strip_html(re.split(r"</li\s*>|<ul\b|<ol\b", p, maxsplit=1, flags=re.I)[0])
        if teksti:
            out.append({"id": None, "teksti": teksti})
    return out


def v_html_p(o):
    """Ei <li>: jaa </p>, <br> ja '•' -kohdista; pudota johtolause 'Opiskelija osaa'."""
    t = _html_vaat(o)
    if not t:
        return []
    out = []
    for p in re.split(r"</p>|<br\s*/?>|•", t, flags=re.I):
        s = strip_html(p)
        if not s:
            continue
        if re.fullmatch(r"(Opiskelija|Opiskelijan)( osaa)?:?", s, flags=re.I):
            continue
        out.append({"id": None, "teksti": s})
    return out


def v_arv_kohdealue(o):
    out = []
    for kz in (o.get("arviointi") or {}).get("arvioinninKohdealueet") or []:
        s = fi(kz.get("otsikko"))
        if s:
            out.append({"id": (kz.get("koodi") or {}).get("uri"), "teksti": s})
    return out


def v_tavoitteet(o):
    t = o.get("tavoitteet")
    s = strip_html(fi(t)) if isinstance(t, dict) else ""
    return [{"id": None, "teksti": s}] if s else []


def v_arv_lisatiedot(o):
    s = strip_html(fi((o.get("arviointi") or {}).get("lisatiedot")))
    return [{"id": None, "teksti": s}] if s else []


_VAAT_FN = {"av2019": v_av2019, "lista": v_lista, "osa_alueet": v_osa_alueet, "html": v_html,
            "html_p": v_html_p, "arviointi_kohdealue": v_arv_kohdealue,
            "tavoitteet": v_tavoitteet, "arviointi_lisatiedot": v_arv_lisatiedot}


def poimi_vaatimukset(o):
    """-> (vaatimukset, lahde). lahde 'ei', jos mikaan lahde ei tuota sisaltoa."""
    for lahde in VAAT_JARJESTYS:
        v = _VAAT_FN[lahde](o)
        if v:
            for x in v:
                x["lahde"] = lahde
            return v, lahde
    return [], "ei"


def poimi_arviointi(o):
    """-> (kriteerit, teksti, lahde). lahde: osa | geneerinen | osa-alue | lisatiedot | ei."""
    arv = []
    for kz in (o.get("arviointi") or {}).get("arvioinninKohdealueet") or []:
        for k in kz.get("arvioinninKohteet") or []:
            for t in k.get("osaamistasonKriteerit") or []:
                arv.append({"kohdealue": fi(kz.get("otsikko")),
                            "kohde": fi(k.get("selite")),
                            "taso": fi((t.get("osaamistaso") or {}).get("otsikko")),
                            "kriteerit": [fi(c) for c in t.get("kriteerit") or []]})
    if arv:
        return arv, None, "osa"
    if o.get("geneerinenArviointiasteikko"):
        return [], None, "geneerinen"
    if o.get("osaAlueet"):
        return [], None, "osa-alue"
    lisa = strip_html(fi((o.get("arviointi") or {}).get("lisatiedot")))
    if lisa:
        return [], lisa, "lisatiedot"
    return [], None, "ei"


def asteikot(o: dict) -> list[dict]:
    """Osan viittaamat yleiset arviointiasteikot (osan oma ja osa-alueiden)."""
    out = []
    g = o.get("geneerinenArviointiasteikko")
    if isinstance(g, dict):
        out.append(g)
    for oa in o.get("osaAlueet") or []:
        a = oa.get("arviointi")
        if isinstance(a, dict):
            out.append(a)
    return [a for a in out if a.get("id") is not None]


def asteikko_rivi(a: dict) -> dict:
    """Yleinen asteikko -> {id, nimi, kohde, tasot:[{koodi, nimi, kriteerit}]}, tasot koodin mukaan."""
    tasot = []
    for t in a.get("osaamistasonKriteerit") or []:
        ot = t.get("osaamistaso") or {}
        tasot.append({"koodi": (ot.get("koodi") or {}).get("arvo"), "nimi": fi(ot.get("otsikko")),
                      "kriteerit": [fi(c) for c in t.get("kriteerit") or []]})
    tasot.sort(key=lambda x: (str(x["koodi"]).zfill(3), x["nimi"]))
    return {"id": a["id"], "nimi": fi(a.get("nimi")), "kohde": fi(a.get("kohde")), "tasot": tasot}


def compact_osa(o: dict) -> dict:
    """Karsittu osarivi (JSON-blob): vain fi/sv/en-fallback-teksti."""
    vaat, lahde = poimi_vaatimukset(o)
    arv, arv_teksti, arv_lahde = poimi_arviointi(o)
    blob = {"osa_id": o.get("id"), "koodiUri": o.get("koodiUri"),
            "nimi": fi(o.get("nimi")).strip(), "laajuus": o.get("laajuus"),
            "vaatimuslahde": lahde, "vaatimukset": vaat,
            "arviointilahde": arv_lahde, "arviointi": arv,
            "osoittamistavat": strip_html(fi(o.get("ammattitaidonOsoittamistavat"))),
            "osa_alueet": [fi(oa.get("nimi")) for oa in o.get("osaAlueet") or []]}
    ast = sorted({a["id"] for a in asteikot(o)})
    if ast:
        blob["asteikko_ids"] = ast
    if arv_teksti:
        blob["arviointi_teksti"] = arv_teksti
    tav = v_tavoitteet(o)
    if tav and lahde != "tavoitteet":
        blob["tavoitteet"] = tav[0]["teksti"]
    return blob
