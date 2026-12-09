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
