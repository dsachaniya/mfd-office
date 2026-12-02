"""Folio numbers as the registrars and CAS statements write them.

The same folio turns up as '1234567/89' in one file, '1234567' in another, ' 1234567 / 89 '
in a CAS and 1234567.0 out of a DBF number field. `norm_folio` tidies a folio for storing
and showing; `folio_key` is what two folio numbers are compared by, so all of the above
match. CAS import and the RTA importers both use these two functions.
"""

from __future__ import annotations

import re
from typing import Any


def norm_folio(value: Any) -> str:
    """Tidy form kept on the folio: no spaces, upper case, check digits kept ('1234567/89')."""
    if value is None:
        return ""
    if isinstance(value, float):
        value = repr(value).removesuffix(".0")
    text = re.sub(r"\s+", "", str(value)).upper()
    if re.fullmatch(r"\d+\.0+", text):  # a number field read as text
        text = text.split(".")[0]
    return text.strip("/")


def folio_key(value: Any) -> str:
    """Comparison key: the part before the check digits, letters and digits only, no leading zeros.
    '1234567/89', '1234567' and '01234567 / 12' all give '1234567'."""
    text = norm_folio(value).split("/")[0]
    text = re.sub(r"[^A-Z0-9]", "", text)
    return text.lstrip("0") or ("0" if text else "")


def same_folio(a: Any, b: Any) -> bool:
    ka, kb = folio_key(a), folio_key(b)
    return bool(ka) and ka == kb
