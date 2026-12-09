# Miele deal monitor

Watches 2ememain.be (2dehands.be) and, later, Facebook Marketplace for second-hand Miele
washers, dryers, washer-dryers, fridges and freezers built 2019 or later, and alerts via Telegram.

## Setup

```bash
git clone https://github.com/hubertlapinski3-cmyk/DealsScrap.git && cd DealsScrap
python3 -m venv .venv && . .venv/bin/activate && pip install -e '.[dev]'
cp .env.example .env && chmod 600 .env      # put TELEGRAM_BOT_TOKEN in it with an editor
python scripts/get_chat_id.py               # after sending /start to the bot; put the id in TELEGRAM_CHAT_ID
python -m miele_monitor --check
python scripts/test_alert.py                # two sample alerts
```

## Running

| Command | What it does |
|---|---|
| `python -m miele_monitor` | 24/7 service: scheduler, Telegram commands, heartbeat, digest, daily prune |
| `python -m miele_monitor --once` | run every enabled source once, send alerts, exit |
| `python -m miele_monitor --seed-only` | store the current listings without alerting, exit |
| `python -m miele_monitor --dry-run [--fixtures tests/fixtures] [--show-dropped]` | print would-be alerts; sends and stores nothing |
| `python -m miele_monitor --check` | validate config.yaml, models.yaml and .env |

The first run of a source seeds the database silently and sends "seeded N listings".

Telegram commands (only from TELEGRAM_CHAT_ID): `/status`, `/pause [source|all]`, `/resume [source|all]`,
`/runnow [source]`, `/last [n]`, `/maxprice <type> <eur>`, `/radius <km>` (also changes the server-side search
radius), `/unknown instant|digest|off`, `/setyear <MODEL> <year_min> [year_max] [note]`, `/delyear <MODEL>`,
`/models`, `/rescan`, `/test`, `/help`. Runtime changes are stored in the database and override config.yaml.

## Run 24/7

Both options keep `data/` (database and rotating log `data/monitor.log`) on the host. Stopping sends SIGTERM:
the service stops polling, lets a running fetch finish and closes the database.

### Docker Compose (Raspberry Pi 4/5 with 64-bit OS, or any small VPS)

```bash
# once: install Docker (https://docs.docker.com/engine/install/), then in the repository folder:
mkdir -p data && sudo chown 1000:1000 data
docker compose up -d --build
docker compose logs -f                      # follow the log
docker compose restart                      # after editing config.yaml or models.yaml
git pull && docker compose up -d --build    # update
docker compose down                         # stop
```

### systemd (no Docker)

```bash
sudo useradd --system --create-home --home-dir /opt/miele-monitor miele
sudo -u miele git clone https://github.com/hubertlapinski3-cmyk/DealsScrap.git /opt/miele-monitor/src-tmp
sudo -u miele sh -c 'mv /opt/miele-monitor/src-tmp/* /opt/miele-monitor/src-tmp/.[!.]* /opt/miele-monitor/ && rmdir /opt/miele-monitor/src-tmp'
cd /opt/miele-monitor
sudo -u miele python3 -m venv .venv && sudo -u miele .venv/bin/pip install .
sudo -u miele cp .env.example .env && sudo chmod 600 .env && sudo -u miele nano .env
sudo -u miele mkdir -p data
sudo cp deploy/miele-monitor.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now miele-monitor
journalctl -u miele-monitor -f              # follow the log
```

Python 3.11 or newer is required (Raspberry Pi OS Bookworm ships 3.11).

### Rotating the bot token

In Telegram, @BotFather → `/revoke` → choose the bot; put the new token in `.env` and restart
(`docker compose restart` or `sudo systemctl restart miele-monitor`).

## Model years

`models.yaml` maps Miele model codes to year ranges. Every entry is `verified: false` with null years
until someone reads the launch date from a primary source. Precedence when a listing has a model code:

1. an explicit year in the listing itself (never overridden);
2. the legacy rule: W/T + 4 digits, Novotronic, Softtronic, Navitronic -> too old (laundry only,
   `year.legacy_codes_too_old`);
3. a manual override set from Telegram (`/setyear`, stored in the database);
4. a verified `models.yaml` entry;
5. evidence from other listings (two or more independent built/age observations, all 2019+).

Unknown-year alerts start with `[?]`, carry a ready-to-copy question for the seller and, when the
model code is known but unverified, a link to the EPREL public database with the model code to paste
into its search box (washers and washer-dryers link the `washingmachines2019` group page; other groups
link the EPREL home page until their page format is verified).

What EPREL can and cannot tell you: registration in EPREL became mandatory on 1 January 2019 for
models placed on the EU market from then on, and that includes older models still being sold at that
date. A model being present in EPREL therefore does not prove that a unit was made in 2019 or later.
Only the "on-market start date" shown on the model's page counts, and only as a likely signal for
`/setyear`: units of a model launched in 2020 were built in 2020 or later, but a model launched in
2017 and still listed can have units from either side of 2019.

### EPREL (not active)

EPREL, the EU energy label database, shows an "on-market start date" per model. Its Public API needs
an API key, requested from the European Commission with a digitally signed request (a Belgian eID
can sign it). When you have a key, put it in `.env` as `EPREL_API_KEY=` and set
`year_sources.eprel.enabled: true` in `config.yaml`. `year_sources/eprel.py` is a stub: no network
call is implemented yet.
