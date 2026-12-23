# DealsScrap: Bosch and Miele deals

**Installation sur Linux, pas à pas en français : [INSTALLATION.md](INSTALLATION.md)**

Finds second-hand Bosch and Miele washers, heat pump dryers and built-in dishwashers built 2018 or later:

- a monitor checks 2ememain.be (2dehands.be) about 5 times a day and alerts via Telegram;
- a browser add-on puts a sticker (build year, deal rating) on the Facebook Marketplace listings you look at;
- both fill one sorted list, served by your own Linux computer. No paid service is involved.

## Browser add-on (Facebook Marketplace)

The add-on only reads listings already on your screen. It never scrolls, clicks or opens pages, and the
server never contacts Facebook. Meta's terms forbid collecting data by automated means without permission and
make no exception for add-ons, so a small risk for your account remains. An unattended Facebook scraper is
deliberately not included.

1. On the Linux computer, after the setup below: `pip install '.[photos]'`, then `python -m miele_monitor --web`
   (or Docker / `deploy/dealsscrap-web.service`). The first photo comparison downloads a model of about 350 MB.
2. Show the token: `cat data/web_token`.
3. Install the add-on on the computer where you browse:
   - Chrome, Edge, Brave: `chrome://extensions`, Developer mode, Load unpacked, choose the `extension` folder.
   - Firefox 140+: `about:debugging`, This Firefox, Load Temporary Add-on, choose `extension/manifest.json`.
     Firefox removes temporary add-ons when it closes; a permanent one must be signed by Mozilla.
4. In the add-on options, enter `http://<address of the Linux computer>:8787` and the token.

The add-on button opens the list. Do not open port 8787 to the internet: the connection is plain HTTP.

| Sticker | Meaning |
|---|---|
| Bon deal | at most 50 % of the new price and below the median of comparable listings; with fewer than 5 of those, the new price alone decides |
| Prix correct | only one of the two conditions |
| Trop cher | neither condition |

"Modèle neuf équivalent" means the exact model is not in `prices.csv` (usually no longer sold): the price is the
median for that brand and type. Update `prices.csv` now and then; shop prices move.

Year evidence, strongest first: year or Bosch FD number in the text or on the photo (FD 9805 = May 2018), the model
family in `models.yaml`, then look-alike photos. The last one is a hint only: it starts empty, learns from listings
whose year is known, and `python -m miele_monitor.photos` measures how often it is right on your own data.

## 2ememain

The terms of 2ememain forbid repeated and systematic extraction from its listing database. The monitor makes few,
slow requests, but running it is your own decision; the site's saved searches with e-mail alerts are the
alternative it offers itself.

## Setup

On Linux, `./install.sh` does all of this and starts the bot at boot ([guide in French](INSTALLATION.md)). By hand:

```bash
git clone https://github.com/hubertlapinski3-cmyk/DealsScrap.git && cd DealsScrap
python3 -m venv .venv && . .venv/bin/activate && pip install -e '.[dev,photos]'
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
| `python -m miele_monitor --web` | server for the browser add-on and the sorted list |
| `python -m miele_monitor --check` | validate config.yaml, models.yaml and .env |

The first run of a source stores the current listings, then sends the best deals among them (`/deals`).

### The Telegram bot

After each 2ememain run (about 5 a day) the bot sends every new good deal, best first: photo, price, year range, price
of the new machine, rating, distance, link and a message to copy for the seller. A listing is sent once, and again only
when its price drops. `alerts.max_per_run` (10) limits one run; `/deals` shows the rest.

- `/deals [lave-linge|seche-linge|lave-vaisselle]`: the 10 best listings now; `/cherche`: search now.
- `/pause` and `/resume` stop and restart the search. To remove 2ememain for good, set
  `sources.tweedehands.enabled: false`; the bot still answers.
- Facebook: send a screenshot of the search results or of one listing, a photo of the rating plate (price as caption),
  or the listing text. The bot does not open links and does not search Facebook: Meta's terms forbid automated
  collection. For new Facebook listings, switch on the alerts of a saved Marketplace search in the Facebook app.
- Reading images needs `pip install '.[photos]'`. Images are read on your computer and not kept.

All commands (only from TELEGRAM_CHAT_ID): `/status`, `/pause [source|all]`, `/resume [source|all]`,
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
docker compose restart                      # after editing config.yaml, models.yaml or prices.csv
git pull && docker compose up -d --build    # update
docker compose down                         # stop
```

### systemd (no Docker)

```bash
sudo useradd --system --create-home --home-dir /opt/miele-monitor miele
sudo -u miele git clone https://github.com/hubertlapinski3-cmyk/DealsScrap.git /opt/miele-monitor/src-tmp
sudo -u miele sh -c 'mv /opt/miele-monitor/src-tmp/* /opt/miele-monitor/src-tmp/.[!.]* /opt/miele-monitor/ && rmdir /opt/miele-monitor/src-tmp'
cd /opt/miele-monitor
sudo -u miele python3 -m venv .venv && sudo -u miele .venv/bin/pip install '.[photos]'
sudo -u miele cp .env.example .env && sudo chmod 600 .env && sudo -u miele nano .env
sudo -u miele mkdir -p data
sudo cp deploy/miele-monitor.service deploy/dealsscrap-web.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now miele-monitor dealsscrap-web
journalctl -u miele-monitor -f              # follow the log
```

Python 3.11 or newer is required (Raspberry Pi OS Bookworm ships 3.11).

### Rotating the bot token

In Telegram, @BotFather → `/revoke` → choose the bot; put the new token in `.env` and restart
(`docker compose restart` or `sudo systemctl restart miele-monitor`).

## What config.yaml decides

| Setting | Now | To go back to the first version (Miele only) |
|---|---|---|
| `brands` | miele, bosch | `[miele]` |
| `categories` | washers, dryers, washer-dryers, dishwashers | `fridge: true`, `freezer: true`, `dishwasher: false` |
| `filters.min_year` | 2018 | 2019 |
| `filters.max_price_eur` | no limit, the rating decides | `{washer: 900, dryer: 900, washer_dryer: 1200, fridge: 1500, freezer: 900}` |
| `requirements` | heat pump, built-in, 10 kg, front loading | remove the block |
| `alerts.only_deals` | true | false: every listing that passes |
| `alerts.max_per_run` | 10 | 0: no limit |
| `location.max_distance_km` | 200 | 60 |
| `sources.tweedehands` | about 5 runs a day | `interval_min: 10`, `jitter_sec: 120` |

Settings changed from Telegram (`/maxprice`, `/radius`, `/unknown`) are kept in the database and still win over this file.

## Model years

`models.yaml` maps model codes to year ranges. `verified: true` needs a primary source that states the date;
`estimate_min` / `estimate_max` hold sourced but indirect ranges, which give a likely year only. Precedence when a listing has a
model code:

1. an explicit year in the listing itself (never overridden);
2. the legacy rule: W/T + 4 digits, Novotronic, Softtronic, Navitronic -> too old (laundry only,
   `year.legacy_codes_too_old`);
3. a manual override set from Telegram (`/setyear`, stored in the database);
4. a verified `models.yaml` entry;
5. evidence from other listings (two or more independent built/age observations, all `filters.min_year` or later).

Bosch FD numbers count as an explicit year. The estimates come after step 5. Unknown-year alerts start with `[?]`, carry a ready-to-copy question for the seller and, when the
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
