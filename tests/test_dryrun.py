import re

from miele_monitor.main import cli


def test_dry_run_from_fixtures(capsys, root, monkeypatch):
    monkeypatch.chdir(root)
    assert cli(["--config", str(root / "tests" / "fixtures" / "config_miele.yaml"), "--dry-run", "--fixtures", str(root / "tests" / "fixtures")]) == 0
    out = capsys.readouterr().out
    m = re.search(r"fetched (\d+), would alert (\d+)", out)
    assert m and int(m.group(2)) > 10
    body = out.lower()
    for bad in ("vaisselle", "vaatwas", "stofzuiger", "aspirateur", "dampkap", "induction", "oven "):
        assert bad not in body
    assert "year: likely 2023+ (3 years old)" in body
    assert "price on request" in body and "\nfree\n" in body
