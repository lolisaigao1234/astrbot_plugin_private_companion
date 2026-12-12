"""Seasonal limits for automatic daily outfits, independent of the host clock."""

from datetime import date
import re

from .models import WardrobeItem


_HALLOWEEN = re.compile(r"万圣|萬聖|(?<![a-z0-9])halloween(?![a-z0-9])", re.IGNORECASE | re.ASCII)


def has_halloween_marker(*fields: str) -> bool:
    return any(_HALLOWEEN.search(text) for text in fields)


def allows_daily_outfit(local_date: str, *fields: str) -> bool:
    """Only an explicit holiday marker restricts a garment to October."""
    if not has_halloween_marker(*fields):
        return True
    try:
        return date.fromisoformat(local_date).month == 10
    except (ValueError, TypeError):
        return False


def allows_daily_garment(local_date: str, item: WardrobeItem) -> bool:
    return allows_daily_outfit(local_date, item.name, item.description, *item.tags)
