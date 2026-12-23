from datetime import date

import pytest
import yaml

from miele_monitor.year import (
    CONFIRMED,
    LIKELY,
    TOO_OLD,
    UNKNOWN,
    detect_year,
    extract_model_codes,
    parse_model_table,
)

TODAY = date(2026, 12, 9)

TABLE = parse_model_table(yaml.safe_load("""
models:
  - {pattern: "WWD320", type: washer, verified: true, year_min: 2019, year_max: null, source_url: "https://example.org/wwd"}
  - {pattern: "WKB*", type: washer, verified: true, year_min: 2014, year_max: 2018, source_url: "https://example.org/wkb"}
  - {pattern: "TCF*", type: dryer, verified: true, year_min: 2017, year_max: 2022, source_url: "https://example.org/tcf"}
  - {pattern: "WCR870", type: washer, verified: false, year_min: null, year_max: null, source_url: "https://example.org/wcr"}
"""))


def y(title, desc="", posted=None, models=TABLE):
    return detect_year(title, desc, min_year=2019, today=TODAY, posted=posted, models=models)


@pytest.mark.parametrize("title,desc,status,year", [
    # explicit manufacture year
    ("Miele wasmachine bouwjaar 2021", "", CONFIRMED, 2021),
    ("Miele droogkast", "Bouwjaar: 2020, werkt perfect", CONFIRMED, 2020),
    ("Lave-linge Miele", "Année de fabrication 2022", CONFIRMED, 2022),
    ("Miele dryer", "Manufactured in 2019, barely used", CONFIRMED, 2019),
    ("Miele wasmachine bouwjaar 2016", "", TOO_OLD, 2016),
    ("Sèche-linge Miele", "fabriqué en 2014", TOO_OLD, 2014),
    # purchase years are likely, never confirmed
    ("Miele wasmachine", "Gekocht in 2022 bij Vanden Borre", LIKELY, 2022),
    ("Miele W1", "Aangekocht in maart 2021", LIKELY, 2021),
    ("Lave-linge Miele", "Acheté en 2020, facture disponible", LIKELY, 2020),
    ("Miele washer", "Bought 2023, moving abroad", LIKELY, 2023),
    ("Miele droogkast", "Gekocht in 2015", TOO_OLD, 2015),
    ("Lave-vaisselle Miele - mai 2023", "", LIKELY, 2023),
    # generic context
    ("Miele wasmachine uit 2020", "", LIKELY, 2020),
    ("Machine à laver Miele de 2021", "", LIKELY, 2021),
    ("Miele frigo", "depuis 2019 chez nous", LIKELY, 2019),
    ("Miele koelkast van 2012", "", TOO_OLD, 2012),
    ("Miele W1 2021", "", LIKELY, 2021),  # bare year in the title
    # warranty and future years ignored
    ("Miele wasmachine", "Nog garantie tot 2027", UNKNOWN, None),
    ("Lave-linge Miele", "garantie jusqu'à 2026 incluse", UNKNOWN, None),
    ("Miele dryer", "warranty until 2025", UNKNOWN, None),
    ("Miele wasmachine 2031", "", UNKNOWN, None),
    ("Miele wasmachine", "Gekocht 2018, garantie tot 2028", TOO_OLD, 2018),
    # bare years in the description do not count
    ("Miele wasmachine", "Verhuis op 15/12/2026, ophalen voor 2026", UNKNOWN, None),
    # conflicting same-strength evidence: newest wins; manufacture beats purchase
    ("Miele droogkast", "uit 2017, motor vervangen, gekocht in 2020", LIKELY, 2020),
    ("Miele wasmachine", "gekocht in 2021, bouwjaar 2018", TOO_OLD, 2018),
    # relative age
    ("Miele wasmachine 3 jaar oud", "", LIKELY, 2023),
    ("Miele droogkast", "Slechts 2 jaar gebruikt", LIKELY, 2024),
    ("Lave-linge Miele", "Elle a 4 ans, très bon état", LIKELY, 2022),
    ("Sèche-linge Miele", "âgé de 2 ans", LIKELY, 2024),
    ("Miele washer", "only two years old", LIKELY, 2024),
    ("Miele wasmachine 12 jaar oud", "", TOO_OLD, 2014),
    ("Lave-linge Miele", "garantie de 2 ans", UNKNOWN, None),
    ("Miele koelkast", "deux ans d'utilisation", LIKELY, 2024),
])
def test_text_rules(title, desc, status, year):
    r = y(title, desc)
    assert (r.status, r.year) == (status, year), r


def test_relative_age_uses_listing_date():
    r = y("Miele wasmachine 2 jaar oud", posted=date(2025, 1, 5))
    assert (r.status, r.year) == (LIKELY, 2023)


@pytest.mark.parametrize("title,desc,status,code", [
    ("Miele W1 WWD 320 WPS", "", LIKELY, "WWD320"),
    ("Miele WKB 120 WPS A+++ 8 kg 1600 toeren", "", TOO_OLD, "WKB120"),
    ("Miele TCF 620 WP", "", UNKNOWN, "TCF620"),  # range straddles 2019, no signals
    ("Miele TCF 620 WP", "PerfectDry, via de app te bedienen, Miele@home", LIKELY, "TCF620"),
    ("Miele WCR870 WPS TwinDos", "", UNKNOWN, "WCR870"),  # unverified entry: signals do not help
    ("Miele wasmachine TwinDos PowerWash", "", UNKNOWN, None),  # signals alone never raise
    ("Miele wasmachine", "Energieklasse A, 48 kWh/100 cycli", UNKNOWN, None),
    ("Miele WWD 320 WPS", "bouwjaar 2018", TOO_OLD, "WWD320"),  # explicit text beats model table
])
def test_model_rules(title, desc, status, code):
    r = y(title, desc)
    assert r.status == status, r
    assert r.model_code == code


def test_signals_recorded():
    r = y("Miele TCF 620 WP", "klasse A, 49 kWh/100 cycli, TwinDos")
    assert "new A-G energy label" in r.signals and "TwinDos" in r.signals


@pytest.mark.parametrize("text,codes", [
    ("Miele WWD 320 WPS", ["WWD320"]),
    ("miele wcr870wps", ["WCR870"]),
    ("TWF-760 WP en WCI 660", ["TWF760", "WCI660"]),
    ("Miele KFN 4795 DD koelkast", ["KFN4795"]),
    ("Inbouwfrigo Miele K 7448 C", ["K7448"]),
    ("Miele FN 28263 ws", ["FN28263"]),
    ("Miele W1 Excellence 8 kg", []),
    ("Miele G7200 lave-vaisselle", ["G7200"]),
    ("Miele 1600 toeren", []),
])
def test_extract_model_codes(text, codes):
    assert extract_model_codes(text) == codes


def test_labels():
    assert y("Miele wasmachine bouwjaar 2021").label(2019) == "confirmed 2021"
    assert y("Miele wasmachine gekocht in 2022").label(2019).startswith("likely 2022+ (bought 2022)")
    assert y("Miele WWD 320").label(2019) == "likely 2019+ (model WWD320 from 2019)"
    assert y("Miele wasmachine").label(2019) == "unknown"
