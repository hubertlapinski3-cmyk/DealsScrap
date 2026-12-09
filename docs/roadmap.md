# Roadmap

M6 (next, after 2ememain has run cleanly for a few days): Facebook Marketplace source behind
`sources.facebook.enabled`, manual login script, checkpoint detection, fixtures, tests.

M7: deal scoring from price history, README completion.

## M8 (optional, not built): photo-based year detection

For `[?]` candidates within price limits only:
- send up to 3 listing photos to the Claude API (vision) to read a model code or type plate and to
  classify the control-panel generation (pre-W1/T1 vs W1/T1 and later);
- daily budget cap (number of calls and estimated cost), `ANTHROPIC_API_KEY` in `.env`;
- results feed `year.py` as likely only; never confirmed unless a model code is read and that code
  has a verified year (models.yaml or /setyear);
- cache the result per listing so a listing is analysed at most once.
