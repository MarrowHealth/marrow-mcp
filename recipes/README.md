# Recipes: receive Marrow's Automations

Marrow's Automations (Export, Automated) POST a file of your data to any
URL on a schedule, from the phone, with the app closed. One automation is
one kind of data (daily metrics, workouts, strength sets, the food diary,
symptoms), one format (JSON or CSV), one date range, one URL, one cadence,
and any headers you type (a bearer token, a webhook secret).

What arrives for daily metrics in JSON:

```json
{"data": {"metrics": [
  {"name": "step_count", "units": "count", "data": [{"date": "2026-10-21", "qty": 8746}]},
  {"name": "heart_rate", "units": "bpm", "data": [{"date": "2026-10-21", "Avg": 71, "Min": 52, "Max": 148}]},
  {"name": "sleep_analysis", "units": "h", "data": [{"date": "2026-10-21", "totalSleep": 7.4, "deep": 1.1, "rem": 1.6, "core": 4.7, "awake": 0.3, "sleepStart": "2026-10-20 23:10", "sleepEnd": "2026-10-21 06:50"}]}
]}}
```

The shape follows Health Auto Export's metrics export, so a receiver written
for that app needs small changes only: dates are plain days and the values
are reconciled across phone and watch before they leave the phone. "Since
last run" re-sends the last two days on purpose, so key your store by
(metric, date) and let the latest write win. Any 2xx counts as delivered.
Full reference: <https://marrowhealthapp.com/automations>.

| Receiver | Recipe |
|---|---|
| Home Assistant | [home-assistant.md](home-assistant.md): webhook trigger, template sensors |
| n8n | [n8n.md](n8n.md): importable workflow, Webhook then Edit Fields |
| Google Sheets | [apps-script.md](apps-script.md): daily JSON rows keyed by metric and day |
| InfluxDB 2 or 3 | [influxdb.md](influxdb.md): a 30-line bridge to line protocol, or Telegraf |

Three rules keep any receiver robust: answer 2xx fast and do the work after,
archive the raw body before parsing it, and treat every delivery as
latest-wins.

For a finished project on top of the InfluxDB recipe (every automation kind,
Grafana dashboard, Docker Compose, demo data), see
[Body Ops](https://github.com/MarrowHealth/built-with-marrow/tree/main/projects/body-ops)
in Built with Marrow.

### Retrying a webhook

Newer Marrow clients add an `Idempotency-Key` header to data requests. An identical retry to the same destination carries the same key until success. A changed body or the next successful delivery cycle gets a different key. A custom header with this name takes precedence.

Authenticate the request first. For a SQLite receiver, [this example](webhook_receipts.py) commits a receipt with the write. Return success for both a new write and an identical replay. Keep receipts for at least your retry horizon and remove them when deleting a destination. For older clients without a key, preserve your existing record upserts. Use a unique record identifier, or metric and date for a daily total. Those upserts are still needed when the next batch overlaps a previous one. An append-only receiver that ignores the header can write duplicates.
