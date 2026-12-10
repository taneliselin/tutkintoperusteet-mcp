"""Monikielisten kenttien ja HTML:n kasittely."""
import html as _html
import re


def fi(m) -> str:
    """Monikielinen kentta ({'fi':..,'sv':..}) -> teksti. fi, sitten sv, sitten en."""
    if not isinstance(m, dict):
        return ""
    return m.get("fi") or m.get("sv") or m.get("en") or ""


def strip_html(html) -> str:
    """Poistaa tagit ja purkaa HTML-entiteetit (&nbsp; jne.); tyhjat valit tiivistetaan."""
    if not html:
        return ""
    return re.sub(r"\s+", " ", _html.unescape(re.sub(r"<[^>]+>", " ", html))).strip()
