import copy

import pytest
import yaml

from miele_monitor.config import ConfigError, load_config, load_secrets, parse_config
from tests.conftest import FAKE_TOKEN


def base(root):
    return yaml.safe_load((root / "tests" / "fixtures" / "config_miele.yaml").read_text(encoding="utf-8"))


def test_repo_config_loads(root):
    cfg = load_config(root / "tests" / "fixtures" / "config_miele.yaml")
    assert cfg.location.postcode == "1000"
    assert cfg.filters.min_year == 2019
    assert "wine_cooler" not in cfg.enabled_types()
    assert cfg.sources["tweedehands"].enabled is True
    assert cfg.sources["facebook"].enabled is False
    assert cfg.sources["facebook"].get("city_slug") == "brussels"
    assert "kapot" in cfg.filters.exclude_words


@pytest.mark.parametrize("path,value", [
    (("location", "postcode"), "10000"),
    (("location", "max_distance_km"), "far"),
    (("filters", "min_year"), 1990),
    (("categories", "toaster"), True),
    (("alerts", "heartbeat_time"), "9am"),
    (("filters", "send_unknown_year"), "yes"),
])
def test_invalid_values_rejected(root, path, value):
    raw = copy.deepcopy(base(root))
    raw[path[0]][path[1]] = value
    with pytest.raises(ConfigError):
        parse_config(raw)


def test_missing_section(root):
    raw = base(root)
    del raw["filters"]
    with pytest.raises(ConfigError, match="filters"):
        parse_config(raw)


def test_secrets_from_env(monkeypatch, tmp_path):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", FAKE_TOKEN)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    monkeypatch.delenv("TELEGRAM_ERROR_CHAT_ID", raising=False)
    s = load_secrets(tmp_path / "absent.env", require_chat=True)
    assert s.chat_id == "42" and s.error_chat_id is None
    assert FAKE_TOKEN not in repr(s)


def test_secrets_missing_chat(monkeypatch, tmp_path):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", FAKE_TOKEN)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    with pytest.raises(ConfigError, match="get_chat_id"):
        load_secrets(tmp_path / "absent.env", require_chat=True)


def test_secrets_missing_token(monkeypatch, tmp_path):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    with pytest.raises(ConfigError):
        load_secrets(tmp_path / "absent.env")


def test_env_file_read(monkeypatch, tmp_path):
    for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "TELEGRAM_ERROR_CHAT_ID"):
        monkeypatch.delenv(k, raising=False)
    env = tmp_path / ".env"
    env.write_text(f"TELEGRAM_BOT_TOKEN={FAKE_TOKEN}\nTELEGRAM_CHAT_ID=7\nTELEGRAM_ERROR_CHAT_ID=\n")
    s = load_secrets(env)
    assert s.chat_id == "7" and s.error_chat_id is None


def test_year_and_unknown_mode(root):
    cfg = load_config(root / "tests" / "fixtures" / "config_miele.yaml")
    assert cfg.year.legacy_codes_too_old is True and cfg.year.eprel_enabled is False
    assert cfg.alerts.unknown_year_mode == "instant" and cfg.alerts.digest_hours == 3
    raw = base(root)
    raw["alerts"]["unknown_year_mode"] = "sometimes"
    with pytest.raises(ConfigError, match="unknown_year_mode"):
        parse_config(raw)
