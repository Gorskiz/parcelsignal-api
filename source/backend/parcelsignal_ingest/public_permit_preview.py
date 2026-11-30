"""Explicit public projection: never serialize a member permit record."""

import re


def public_permit_preview(records: list[dict]) -> dict:
    if not records:
        return {"preview": None}
    record = records[0]
    category = str(record.get("type") or "").strip().lower()
    categories = {
        "building": "Building permit", "building permit": "Building permit",
        "demolition": "Demolition permit", "demolition permit": "Demolition permit",
        "development": "Development permit", "development permit": "Development permit",
        "plumbing": "Plumbing permit", "plumbing permit": "Plumbing permit",
        "renovation": "Renovation permit", "renovation permit": "Renovation permit",
    }
    issued = str(record.get("issued_date") or "")
    year = issued[:4] if re.match(r"^(19|20)\d{2}-\d{2}-\d{2}", issued) else None
    return {"preview": {"category": categories.get(category, "Municipal permit"), "year": year}}
