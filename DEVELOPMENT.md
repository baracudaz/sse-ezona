# Development

Developer documentation for the SSE eZóna Home Assistant integration. User documentation is in Slovak in [README.md](README.md).

## Prerequisites

- Python 3.14+
- Docker and Docker Compose
- Home Assistant itself isn't needed: `make install` puts the version pinned in `requirements.txt` into `.venv`

## Setup

```bash
# Clone the repository
git clone https://github.com/baracudaz/sse-ezona.git
cd sse-ezona

# Create a .venv and install dependencies (needed for make test/lint/format below)
make install

# Start a Home Assistant container on http://localhost:8124 with this integration mounted
make docker-up

# View logs
make docker-logs
```

The container uses the `stable` Home Assistant image. `make docker-restart` keeps the image that is already downloaded; to move to a new Home Assistant release, run `docker compose pull homeassistant && docker compose up -d homeassistant`.

Home Assistant keeps its state in `.data/config`. On a fresh checkout Docker Desktop can't create the mount point for `config/configuration.yaml` inside it, so `make docker-up` creates `.data/config/configuration.yaml` first. If you run `docker compose up` directly, run `mkdir -p .data/config && touch .data/config/configuration.yaml` before it.

## Tests and linting

```bash
make test           # run all tests
make test-coverage  # with coverage report
make check          # ruff format --check + ruff check (what CI runs)
make dev            # format, lint and test
```

The test harness is `pytest-homeassistant`, which Home Assistant core publishes with the same version as `homeassistant`; bump both together in `requirements.txt`.

## Portal API

Found by inspecting the eZóna web app; there is no public documentation.

- API base `https://ezona-zds.sse.sk/sse-gw/api/public/`, header `Authorization: Bearer <token>`.
- Login: `/sse-gw/auth/api/public/login/v1/{start,authenticate,wait,...}`. The token is opaque, valid about 2 hours, with no refresh token.
- The portal allows one session per account; logging in from Home Assistant may log the user out of the browser.

| Endpoint | Purpose |
|----------|---------|
| `user/v1/info` | Delivery points |
| `delivery-point/v1/{id}/delivery-point-info` | Tariff, advance payment, owed amount |
| `invoice/v1/balance?commodityType=ELECTRICITY` | Outstanding amount and overpayment |
| `invoice/v1?periodFrom=&periodTo=&commodityType=` | Invoices and advance schedules |
| `invoice/v1/{invoiceId}` | Invoice detail, including `endPrices` and the cost breakdown |
| `delivery-point/v1/{id}/consumption` | Billed consumption per settlement period; `enabledOperations` lists `PROFILE_DATA` when profile data exists |
| `delivery-point/v1/{id}/consumption/profile-measurement?periodFrom=&periodTo=&losses=true` | 15-minute profile data (see below) |

Profile data, as seen in December 2026 (`custom_components/sse_ezona/profile.py` has the response shape):

- Each value is the average power in kW over a quarter hour, so its energy is value / 4 kWh. Slots are labelled with local `HH:MM` and no offset; the DST days haven't been seen yet, and the parser's handling of them is an assumption.
- `periodTo` is inclusive. A range of up to 31 days returns the preliminary series (`preConsumption`, from OKTE); a longer one returns only the final series (`consumption`) up to the end of the previous month. The final series hasn't been seen with data yet; this comes from [stullko/hacs-sse-energy](https://github.com/stullko/hacs-sse-energy).
- The gateway's firewall rejects (HTML "request rejected" page) any range whose `periodTo` is about two months back or more, even a short one: on 2026-12-02 an end of 2026-09-01 was rejected, 2026-10-31 accepted. A range ending today is accepted at any length (two years tested), so the integration fetches the final series as one range ending today.
- eZóna doesn't say when the high tariff applies. For IMS meters, SSD doesn't publish it either (its e-mail reply of 2026-12-02 gave the standard D5 VT hours: 00:00–02:00, 10:00–11:00, 15:00–16:00, every day). So the cost uses VT hours entered by the user, else the standard hours of the point's distribution tariff (`distribution.distrTariff`, `distrCompany`, `meteringType` in `delivery-point/v1/{id}`; only SSD D5 IMS is known), else the VT share of the billed consumption.
- `losses=false` returns empty lists; `losses=true` or no parameter returns the data.
- A range without data returns `200` with empty lists. A range of only today failed in the browser without a readable status, so failures are skipped and retried the next day.
- When yesterday's data appears is unknown. While it is missing, the coordinator fetches only the recent (31-day) range again every 3 hours (`PROFILE_RETRY_INTERVAL`), at most 4 times per local day (`PROFILE_RETRIES`, one budget per day in `PROFILE_TZ`, so a day has at most 5 logins). Retries start after each daily fetch that misses yesterday, and at each midnight in `PROFILE_TZ`, when a new yesterday begins, unless the last daily fetch failed. Without the midnight start, a daily fetch in the evening (the daily fetch runs 24 h after the previous one) left the new day unfetched until the next evening (#45). The debug log says when a retry found it, which shows when eZóna publishes.

For 2026 invoices, `endPrices` can be the price *without* the targeted energy aid (31.24 €/MWh excl. VAT lower for eligible households), while the invoice PDF shows the billed price with aid.

## Background and decisions

How the profile import came about, and why it works the way it does.

- **History.** Until November 2026, eZóna had no 15-minute data for the maintainer's points (`enabledOperations` only `DELIVERY_POINT_DETAIL`, empty profile lists), so the community integrations that rely on it ([stullko/hacs-sse-energy](https://github.com/stullko/hacs-sse-energy), [Isiala/ha-sse-ezona](https://github.com/Isiala/ha-sse-ezona)) couldn't show consumption. SSE said the cause was on SSD's side. From 2026-12-01 the preliminary series appeared for a D5 IMS point, while a second point (standard meter) still has none. Issue #31 tracked it.
- **Data source.** The JSON endpoint, not the XLS export of the web app.
- **Merging.** Days are kept as hourly kWh keyed by UTC hour (`profile.py`). A final day replaces a preliminary one, never the other way round. Each run rewrites the hours from the last 31 days, or from the earliest changed day if earlier.
- **Statistic IDs.** `sse_ezona:<eic>_consumption` is the ID Isiala/ha-sse-ezona uses, so switching from that integration continues the series. The base is read from the recorder whenever the archive's first hour changes.
- **Cost.** `sse_ezona:<eic>_cost` (EUR), because the Energy panel only offers "entity tracking the total costs" for external statistics. Hours are priced from the price sensors' hourly history. The VT hours come from the options, else the detected standard hours (only SSD D5 IMS is known), else the VT share of the billed period.
- **Fetch cadence.** Everything once a day: data changes rarely, and each login can log the user out of the browser. The only exception is the profile retries while yesterday is missing.
- **Startup.** Each daily fetch is saved (`last_fetch` in `.storage/sse_ezona.<entry_id>`, parsed data, not the raw responses). While Home Assistant boots, `async_restore` uses it, because the fetch is about ten slow requests that held up the start, and each login can log the user out of the browser. A reload always fetches. So does saved data made with other options or by another integration version, which needs no migration when the dataclasses change. The profile retry budget is saved too.
- **Names.** Entity and statistic names follow the server language; `en.json` stays English (an earlier "Slovak for everyone" version was reverted).

Checked against SSD IMS on the same D5 IMS meter (December 2026):

- eZóna's hourly consumption equals ssd-ims's `actual_consumption` (2026-12-01: 9.851 kWh both).
- The standard D5 hours split the hourly data exactly as the meter's VT/NT registers did, in November and in July (Slovak summer time, not fixed CET).
- The two integrations' costs for one day differ only because ssd-ims priced each hour with the period's VT/NT mix (fixed in ssd-ims 2.7.0 with VT hours, baracudaz/ssd-ims#54).

Contract with ssd-ims: since ssd-ims 2.6.0 the user picks the price entities there (it no longer looks up `sse_ezona` sensors by unique_id). It reads the state as EUR/kWh incl. VAT after the energy aid, and the hourly mean from long-term statistics. Keep the unit, that meaning and `state_class: measurement` stable, or recorded price history breaks.

Still open:

- The DST days (spring and autumn 2027): the parser's handling is an assumption.
- The final `consumption` series has not been seen with data.
- When eZóna publishes yesterday's data (the debug log of the retries will tell).

## Names and translations

Home Assistant names entities in the server language (Settings → System → General), not in each user's profile language, so a server set to English shows English sensor names even to a user with a Slovak profile. External statistics aren't translated at all; `statistic_name` in `coordinator.py` picks Slovak or English by the server language when it writes them. `en.json` stays English.

## Contributing

1. Fork the repository
2. Create a feature branch
3. Make your changes with tests
4. Submit a pull request

User-facing changes must update the Slovak user documentation in `README.md`. Release notes go into `CHANGELOG.md` (in English) under `## Version X.Y.Z`, together with the `version` bump in `custom_components/sse_ezona/manifest.json`.
