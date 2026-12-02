"""GSTIN checks: the 15-character format and its check character, and the GST state codes.

A GSTIN is: state code (2 digits), PAN (10), entity number (1, 1-9 or A-Z), "Z", and a check
character worked out from the first 14 with the base-36 Luhn mod N algorithm.
"""

from __future__ import annotations

import re

CHARS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
FORMAT = re.compile(r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$")

STATES = {
    "01": "Jammu and Kashmir", "02": "Himachal Pradesh", "03": "Punjab", "04": "Chandigarh", "05": "Uttarakhand",
    "06": "Haryana", "07": "Delhi", "08": "Rajasthan", "09": "Uttar Pradesh", "10": "Bihar", "11": "Sikkim",
    "12": "Arunachal Pradesh", "13": "Nagaland", "14": "Manipur", "15": "Mizoram", "16": "Tripura", "17": "Meghalaya",
    "18": "Assam", "19": "West Bengal", "20": "Jharkhand", "21": "Odisha", "22": "Chhattisgarh", "23": "Madhya Pradesh",
    "24": "Gujarat", "26": "Dadra and Nagar Haveli and Daman and Diu", "27": "Maharashtra", "29": "Karnataka",
    "30": "Goa", "31": "Lakshadweep", "32": "Kerala", "33": "Tamil Nadu", "34": "Puducherry",
    "35": "Andaman and Nicobar Islands", "36": "Telangana", "37": "Andhra Pradesh", "38": "Ladakh",
    "97": "Other Territory",
}


def check_char(first14: str) -> str:
    total = 0
    for i, ch in enumerate(first14):
        product = CHARS.index(ch) * (2 if i % 2 else 1)
        total += product // 36 + product % 36
    return CHARS[(36 - total % 36) % 36]


def problem(gstin: str, state_code: str | None = None) -> str | None:
    """Why `gstin` is not valid (a sentence), or None."""
    value = (gstin or "").strip().upper()
    if not FORMAT.match(value):
        return "A GSTIN has 15 characters: the state code, the PAN, an entity number, Z and a check character"
    if value[:2] not in STATES:
        return f"{value[:2]} is not a GST state code"
    if check_char(value[:14]) != value[14]:
        return "This GSTIN's last character does not match the rest. Check it for a typing mistake."
    if state_code and value[:2] != state_code:
        return f"This GSTIN is registered in {STATES[value[:2]]}, not {STATES.get(state_code, state_code)}"
    return None


def is_valid(gstin: str, state_code: str | None = None) -> bool:
    return problem(gstin, state_code) is None
