"""The tz database's links, and :func:`canonical_timezone` (#2106)."""

from __future__ import annotations

import re

import pytest

from serving.utils.timezone_links import TIMEZONE_LINKS, canonical_timezone


@pytest.mark.parametrize(
    "name, zone",
    [
        ("Asia/Calcutta", "Asia/Kolkata"),
        ("Asia/Saigon", "Asia/Ho_Chi_Minh"),
        ("Europe/Kiev", "Europe/Kyiv"),
        ("Pacific/Truk", "Pacific/Chuuk"),
        ("America/Indianapolis", "America/Indiana/Indianapolis"),
        ("Asia/Kolkata", "Asia/Kolkata"),
        ("Not/AZone", "Not/AZone"),
    ],
)
def test_a_link_becomes_its_zone_and_anything_else_stays(name, zone):
    assert canonical_timezone(name) == zone


def test_every_link_names_a_zone_not_another_link():
    """One lookup is enough: no target is itself a link."""
    assert not set(TIMEZONE_LINKS.values()) & set(TIMEZONE_LINKS)


@pytest.mark.parametrize(
    "name",
    [
        "UTC",
        "GMT",
        "Zulu",
        "Universal",
        "Etc/UTC",
        "EST",
        "Japan",
        "PRC",
        "Europe/Amsterdam",
        "Atlantic/Reykjavik",
        "Europe/Oslo",
        "Asia/Kuala_Lumpur",
    ],
)
def test_utc_one_word_names_and_zones_keep_their_own_name(name):
    """``UTC`` (a link to ``Etc/UTC``) and one-word names stay as sent.

    So do zones that only a tzdata.zi built without backzone links to another
    zone with the same rules since 1970: the map must come from a backzone build.
    """
    assert canonical_timezone(name) == name


def test_names_and_zones_are_spelled_as_the_tz_database_spells_them():
    spelled = re.compile(r"[A-Za-z][A-Za-z0-9_+\-]*(?:/[A-Za-z0-9_+\-]+){0,2}")
    for name, zone in TIMEZONE_LINKS.items():
        assert spelled.fullmatch(name), name
        assert spelled.fullmatch(zone), zone
        assert name != zone
