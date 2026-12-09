import json
from datetime import date

import pytest

from miele_monitor.classify import classify, is_part_listing, keyword_type
from miele_monitor.models import Listing
from miele_monitor.sources.tweedehands import parse_search, route_category

EXCLUDE = ["defect", "kapot", "voor onderdelen", "onderdelen", "pour pièces", "en panne", "hors service",
           "niet werkend", "ne fonctionne pas", "gezocht", "recherche", "te koop gevraagd"]


def L(title, desc="", cat=None):
    return Listing(source="t", listing_id="1", url="u", title=title, description=desc, category_id=cat)


def run(title, desc="", cat=None):
    r = route_category(cat)
    return classify(L(title, desc, cat), route_kind=r.kind, route_type=r.type, route_allowed=r.allowed,
                    exclude_words=EXCLUDE)


@pytest.mark.parametrize("title,desc,cat,expected", [
    # category routing
    ("Miele W1 Excellence Active", "", 563, "washer"),
    ("droogkast miele", "", 562, "dryer"),
    ("Miele wasdroogcombinatie WTD 160", "", 3170, "washer_dryer"),
    ("Inbouwfrigo Miele K 7448 C", "", 544, "fridge"),
    ("congélateur miele 6 tiroirs", "", 540, "freezer"),
    # keyword fallback, NL / FR / EN, longest match wins
    ("Miele wasmachine 8kg", "", 553, "washer"),
    ("Miele warmtepompdroger T1", "", None, "dryer"),
    ("Miele wasdroger", "", None, "dryer"),
    ("Miele was-droogcombinatie 7/4 kg", "", None, "washer_dryer"),
    ("Lavante-séchante Miele WTW", "", None, "washer_dryer"),
    ("Lave-linge Miele 9 kg", "", None, "washer"),
    ("Sèche-linge Miele pompe à chaleur", "", None, "dryer"),
    ("Miele washer dryer combo", "", None, "washer_dryer"),
    ("Miele koel-vriescombinatie KFN", "", None, "fridge"),
    ("Miele amerikaanse koelkast", "", None, "fridge"),
    ("Miele diepvriezer FN 28263", "", None, "freezer"),
    ("Miele wijnkoeler KWT", "", None, "wine_cooler"),
    ("Droogkast Miele Novotronic 1490", "", 526, "dryer"),
    ("Miele toestel", "Mooie wasmachine van Miele, 7 kg", 553, "washer"),
    # 2899: keywords decide, restricted to laundry
    ("Miele droogkast tuinhuis", "", 2899, "dryer"),
])
def test_types(title, desc, cat, expected):
    c = run(title, desc, cat)
    assert c.accepted, c
    assert c.type == expected


@pytest.mark.parametrize("title,desc,cat,reason", [
    ("Lave-vaisselle semi-intégré Miele G7200", "", 560, "category"),
    ("Miele Complete C3 stofzuiger", "", 556, "category"),
    ("Miele hogedrukstoomoven DG 4164", "", 552, "category"),
    ("Miele CM5 koffiemachine", "", 545, "category"),
    ("Miele stofzuiger", "", 553, "no appliance"),
    ("Dampkap Miele", "", 538, "no appliance"),
    ("Miele vaatwasser G 1222 SC", "", 1942, "no appliance"),
    ("Plaque à induction Miele", "", 553, "no appliance"),
    ("Miele kmda 7272-fl-u", "", 542, "no appliance"),
    ("Deur voor Miele wasmachine", "", 1982, "category"),
    ("Deur voor Miele wasmachine", "", 553, "part"),
    ("Filtre pour lave-linge Miele", "", None, "part"),
    ("Miele slang voor wasmachine", "", None, "part"),
    ("Pompe de vidange Miele lave-linge", "", None, "part"),
    ("Miele wasmachine defect", "", 563, "exclude word"),
    ("Miele droogkast", "Werkt niet meer, voor onderdelen", 562, "exclude word"),
    ("Lave-linge Miele en panne", "", 563, "exclude word"),
    ("Gezocht: Miele wasmachine", "", 563, "exclude word"),
    ("Samsung wasmachine 8 kg", "", 563, "Miele"),
])
def test_exclusions(title, desc, cat, reason):
    c = run(title, desc, cat)
    assert not c.accepted
    assert reason.lower() in (c.excluded_reason or "").lower() or reason.lower() in c.path


@pytest.mark.parametrize("title,desc,cat", [
    ("Miele wasmachine", "Nooit defect geweest, altijd onderhouden", 563),
    ("Sèche-linge Miele", "Il n'a jamais été en panne", 562),
    ("Miele W1 wasmachine met nieuwe motor van 2022", "", 563),
    ("Miele wasmachine + vaatwasser", "", 563),  # bundle: the title names a target appliance
    ("Machine à laver Miele, très recherchée", "", 563),
    ("Miele wasmachine", "Inclusief toevoerslang en filter gereinigd", 563),
])
def test_not_excluded(title, desc, cat):
    c = run(title, desc, cat)
    assert c.accepted, c


def test_matched_terms_reported():
    t, terms = keyword_type("Miele wasmachine en droogkast")
    assert t == "washer" and terms == ["droogkast", "wasmachine"]
    t, terms = keyword_type("Miele wasdroger")
    assert t == "dryer" and "wasdroger" in terms


def test_part_detector_title_only():
    assert is_part_listing("Miele wasmachine 8 kg") is None
    assert is_part_listing("Motor Miele wasmachine") == "motor"


def test_fixture_listings(fixtures):
    """No dishwashers, vacuums, ovens or hobs survive from real search responses."""
    data = json.loads((fixtures / "search_nocat_postcode_1000_60km.json").read_text(encoding="utf-8"))
    accepted = []
    for x in parse_search(data, "www.2ememain.be", date(2026, 12, 9)):
        r = route_category(x.category_id)
        c = classify(x, route_kind=r.kind, route_type=r.type, route_allowed=r.allowed, exclude_words=EXCLUDE)
        if c.accepted:
            accepted.append((x.title.lower(), c.type))
    assert accepted
    for title, typ in accepted:
        for bad in ("vaisselle", "vaatwas", "stofzuiger", "aspirateur", "oven", "four ", "induction", "dampkap"):
            assert bad not in title, title
        assert typ in ("washer", "dryer", "washer_dryer", "fridge", "freezer")
