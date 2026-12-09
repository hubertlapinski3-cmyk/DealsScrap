# Miele deal monitor

Watches 2ememain.be (2dehands.be) and, optionally, Facebook Marketplace for second-hand Miele
washers, dryers, washer-dryers, fridges and freezers built 2019 or later, and alerts via Telegram.
Full setup and deployment notes arrive with milestone M7.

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
model code is known but unverified, a link to the EPREL public database.

### EPREL (not active)

EPREL, the EU energy label database, shows an "on-market start date" per model. Its Public API needs
an API key, requested from the European Commission with a digitally signed request (a Belgian eID
can sign it). When you have a key, put it in `.env` as `EPREL_API_KEY=` and set
`year_sources.eprel.enabled: true` in `config.yaml`. `year_sources/eprel.py` is a stub: no network
call is implemented yet.
