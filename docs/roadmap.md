# Roadmap

M6 (done differently): Facebook Marketplace through a browser add-on that reads what you display, instead of an
unattended logged-in scraper.

M7 (done): deal rating against shop prices and comparable listings.

M8 (done, free and local): text on photos and look-alike photos, see photos.py.

## Paid alternative for M8 (not built)

For `[?]` candidates within price limits only:
- send up to 3 listing photos to the Claude API (vision) to read a model code or type plate and to
  classify the control-panel generation (pre-W1/T1 vs W1/T1 and later);
- daily budget cap (number of calls and estimated cost), `ANTHROPIC_API_KEY` in `.env`;
- results feed `year.py` as likely only; never confirmed unless a model code is read and that code
  has a verified year (models.yaml or /setyear);
- cache the result per listing so a listing is analysed at most once.
