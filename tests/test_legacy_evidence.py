from datetime import date

import pytest

from miele_monitor.year import (
    LIKELY,
    TOO_OLD,
    UNKNOWN,
    MemoryEvidence,
    ModelKnowledge,
    ModelTable,
    Observation,
    detect_year,
    legacy_generation,
)

TODAY = date(2026, 12, 9)


def y(title, desc="", typ="washer", know=None, key=("2ememain", "m0"), legacy=True):
    return detect_year(title, desc, min_year=2019, today=TODAY, models=know or ModelKnowledge(),
                       appliance_type=typ, legacy_too_old=legacy, listing_key=key)


@pytest.mark.parametrize("text,code", [
    ("Miele W 3241", "W3241"), ("Miele W5873 WPS", "W5873"), ("Miele T 8861 WP", "T8861"),
    ("Droogkast T7950", "T7950"), ("Droogkast Miele Novotronic 1490", "Novotronic"),
    ("Miele Softtronic wasmachine", "Softtronic"), ("Miele Navitronic", "Navitronic"),
    ("Miele WT 2780 was-droogcombinatie", "WT2780"),
])
def test_legacy_detected(text, code):
    assert legacy_generation(text) == code


@pytest.mark.parametrize("text", [
    "Miele W1 Excellence Active", "Miele T1 warmtepompdroger", "Miele W1 Classic", "Miele WWD 320 WPS",
    "Miele TWD 360 WP", "Miele wasmachine 1600 toeren 8 kg", "Miele W1 2021", "KFN 4795 DD",
])
def test_not_legacy(text):
    assert legacy_generation(text) is None


def test_legacy_result_laundry_only():
    r = y("Droogkast Miele Novotronic 1490", typ="dryer")
    assert r.status == TOO_OLD and r.reason == "legacy generation (pre-W1/T1)" and r.legacy
    assert y("Miele W1 Excellence Active").status == UNKNOWN
    assert y("Miele WWD 320 WPS").status == UNKNOWN
    assert y("Miele koelkast K 7448", "naast de oude W 3241", typ="fridge").status == UNKNOWN


def test_bundle_follows_routed_type():
    text = ("Miele wasmachine W 3241 en koelkast KFN 4795", "Koelkast uit 2022")
    assert y(*text, typ="washer").status == TOO_OLD  # routed as washer: the legacy washer decides
    fridge = y(*text, typ="fridge")
    assert fridge.status == LIKELY and fridge.year == 2022


def test_legacy_flag_off():
    assert y("Miele Novotronic droogkast", typ="dryer", legacy=False).status == UNKNOWN


def test_explicit_build_year_beats_legacy():
    assert y("Miele W 3241", "bouwjaar 2009").year == 2009
    r = y("Miele Softtronic", "gekocht in 2020")
    assert r.status == TOO_OLD and r.legacy  # a purchase year does not rescue a legacy model


def know_with(*obs):
    ev = MemoryEvidence()
    for o in obs:
        ev.add(Observation(*o))
    return ModelKnowledge(ModelTable(), {}, ev)


def test_evidence_two_built_gives_likely():
    k = know_with(("WWD320", 2020, "built", "2ememain", "m1"), ("WWD320", 2021, "age", "2ememain", "m2"))
    r = y("Miele WWD 320", know=k)
    assert (r.status, r.year, r.reason) == (LIKELY, 2020, "seen as built 2020 in 2 listings")


def test_evidence_one_listing_is_not_enough():
    k = know_with(("WWD320", 2020, "built", "2ememain", "m1"), ("WWD320", 2021, "built", "2ememain", "m1"))
    assert y("Miele WWD 320", know=k).status == UNKNOWN


def test_evidence_contradiction_blocks_likely():
    k = know_with(("WWD320", 2020, "built", "2ememain", "m1"), ("WWD320", 2021, "built", "2ememain", "m2"),
                  ("WWD320", 2017, "bought", "2ememain", "m3"))
    assert y("Miele WWD 320", know=k).status == UNKNOWN


def test_evidence_purchase_years_never_prove_recent():
    k = know_with(("WWD320", 2022, "bought", "2ememain", "m1"), ("WWD320", 2023, "bought", "2ememain", "m2"))
    assert y("Miele WWD 320", know=k).status == UNKNOWN


def test_evidence_one_old_build_gives_too_old():
    k = know_with(("WKB120", 2016, "built", "2ememain", "m1"))
    r = y("Miele WKB 120", know=k)
    assert (r.status, r.year) == (TOO_OLD, 2016)


def test_evidence_excludes_own_listing():
    k = know_with(("WKB120", 2016, "built", "2ememain", "m0"))
    assert y("Miele WKB 120", know=k, key=("2ememain", "m0")).status == UNKNOWN


def test_evidence_never_overrides_explicit_text():
    k = know_with(("WKB120", 2016, "built", "2ememain", "m1"))
    r = y("Miele WKB 120", "bouwjaar 2020", know=k)
    assert (r.status, r.year) == ("confirmed", 2020)
    r = y("Miele WKB 120", "3 jaar oud", know=k)
    assert (r.status, r.year) == (LIKELY, 2023)


def test_override_beats_table_and_evidence():
    k = know_with(("WWD320", 2016, "built", "2ememain", "m1"))
    k.overrides["WWD320"] = (2019, None)
    r = y("Miele WWD 320", know=k)
    assert r.status == LIKELY and "manual" in r.reason and r.model_verified


def test_observation_exposed_for_mining():
    assert y("Miele WWD 320", "bouwjaar 2021").observation == (2021, "built")
    assert y("Miele WWD 320", "gekocht in 2021").observation == (2021, "bought")
    assert y("Miele WWD 320", "uit 2021").observation == (2021, "bought")
    assert y("Miele WWD 320", "2 jaar oud").observation == (2024, "age")
    assert y("Miele WWD 320 2021").observation is None  # bare title year is not recorded
