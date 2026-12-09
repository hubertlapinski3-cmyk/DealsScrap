import pytest
import yaml

from miele_monitor.year import ModelTableError, load_model_table, parse_model_table


def test_repo_models_yaml_rules(root):
    table = load_model_table(root / "models.yaml")
    assert table.entries
    for e in table.entries:
        assert e.source_url or not e.verified
        if not e.verified:
            assert e.year_min is None and e.year_max is None
        if e.source_url:
            assert e.source_url.startswith("https://")


@pytest.mark.parametrize("entry,msg", [
    ({"pattern": "X1", "verified": True, "year_min": 2020}, "source_url"),
    ({"pattern": "X1", "verified": False, "year_min": 2020, "source_url": "https://a"}, "null years"),
    ({"pattern": "X1", "verified": "yes"}, "true or false"),
    ({"pattern": "X1", "verified": True, "year_min": 1800, "source_url": "https://a"}, "bad year"),
    ({"verified": False}, "pattern"),
])
def test_invalid_entries(entry, msg):
    with pytest.raises(ModelTableError, match=msg):
        parse_model_table({"models": [entry]})


def test_lookup_exact_then_longest_prefix():
    t = parse_model_table(yaml.safe_load("""
models:
  - {pattern: "WW*", verified: false, year_min: null, year_max: null}
  - {pattern: "WWD*", verified: false, year_min: null, year_max: null}
  - {pattern: "WWD320", verified: true, year_min: 2019, year_max: null, source_url: "https://example.org/x"}
"""))
    assert t.lookup("WWD320").pattern == "WWD320"
    assert t.lookup("WWD120").pattern == "WWD*"
    assert t.lookup("WWE300").pattern == "WW*"
    assert t.lookup("TCF620") is None
