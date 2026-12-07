"""SIM-based multi-account identity normalization and per-phone limit helpers.

Enforces:
- Maximum 1 Personal + 1 Creator account (2 total) per distinct verified phone number.
- Unverified phone numbers never consume account slots.
- Normalization prevents duplicate phone representations (+91..., 91..., 0..., spaces/hyphens).
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

VALID_ACCOUNT_TYPES = ("personal", "creator")
MAX_ACCOUNTS_PER_PHONE = 2

_PHONE_STRIP_RE = re.compile(r"[\s\-\(\)]+")
_E164_RE = re.compile(r"^\+[1-9]\d{9,14}$")


def normalize_account_type(account_type: Optional[str]) -> str:
    """Normalize account_type to 'personal' or 'creator'.

    Accepts legacy 'professional' as an alias for 'creator'.
    Raises ValueError for unsupported types.
    """
    if account_type is None or not str(account_type).strip():
        return "personal"
    cleaned = str(account_type).strip().lower()
    if cleaned == "personal":
        return "personal"
    if cleaned in ("creator", "professional"):
        return "creator"
    raise ValueError(f"Invalid account_type '{account_type}'. Must be 'personal' or 'creator'.")


def normalize_phone_number(phone_number: Optional[str]) -> Optional[str]:
    """Normalize a phone number to canonical E.164 format (defaulting 10-digit numbers to +91).

    Returns None when input is None or empty after stripping.
    Raises ValueError when input is malformed.
    """
    if phone_number is None:
        return None
    stripped = _PHONE_STRIP_RE.sub("", str(phone_number).strip())
    if not stripped:
        return None

    if stripped.startswith("+"):
        normalized = stripped
    elif len(stripped) == 10 and stripped.isdigit():
        normalized = f"+91{stripped}"
    elif len(stripped) == 11 and stripped.startswith("0") and stripped[1:].isdigit():
        normalized = f"+91{stripped[1:]}"
    elif len(stripped) == 12 and stripped.startswith("91") and stripped.isdigit():
        normalized = f"+{stripped}"
    else:
        raise ValueError("Invalid phone number format. Expected E.164 format (e.g. +919876543210).")

    if not _E164_RE.match(normalized):
        raise ValueError("Invalid phone number format. Expected E.164 format (e.g. +919876543210).")
    return normalized


async def get_verified_phone_account_summary(db: Any, phone_number: str) -> Dict[str, Any]:
    """Return verified account slot usage and availability for a normalized phone number."""
    clean_phone = normalize_phone_number(phone_number)
    if not clean_phone:
        raise ValueError("Phone number is required.")

    verified_users = await db.users.find(
        {
            "phone_number": clean_phone,
            "$or": [{"is_phone_verified": True}, {"phone_verified": True}],
        },
        {"account_type": 1},
    ).to_list(length=10)

    seen_types: List[str] = []
    for doc in verified_users:
        try:
            acct_type = normalize_account_type(doc.get("account_type"))
        except ValueError:
            acct_type = "personal"
        if acct_type not in seen_types:
            seen_types.append(acct_type)

    existing_types = [t for t in VALID_ACCOUNT_TYPES if t in seen_types]
    available_types = [t for t in VALID_ACCOUNT_TYPES if t not in existing_types]
    account_count = len(verified_users)
    max_reached = account_count >= MAX_ACCOUNTS_PER_PHONE or len(available_types) == 0
    eligible = not max_reached

    if max_reached:
        message = "This phone number has reached its two-account limit (1 Personal + 1 Creator)."
    elif not existing_types:
        message = "Phone number is eligible for both Personal and Creator accounts."
    else:
        remaining = available_types[0].capitalize()
        message = f"Phone number is eligible for a {remaining} account."

    return {
        "phone_number": clean_phone,
        "eligible": eligible,
        "existing_types": existing_types,
        "available_types": available_types,
        "max_reached": max_reached,
        "account_count": account_count,
        "personal_available": "personal" in available_types,
        "creator_available": "creator" in available_types,
        "message": message,
    }
