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
- When yesterday's data appears is unknown. While it is missing, the coordinator fetches only the recent (31-day) range again every 3 hours, at most 4 times after each daily fetch (`PROFILE_RETRY_INTERVAL`, `PROFILE_RETRIES`). The debug log says when a retry found it, which shows when eZóna publishes.

For 2026 invoices, `endPrices` can be the price *without* the targeted energy aid (31.24 €/MWh excl. VAT lower for eligible households), while the invoice PDF shows the billed price with aid.

## Names and translations

Entity and statistic names are Slovak whatever the Home Assistant server language: nearly all eZóna customers speak Slovak. Home Assistant names entities in the server language and falls back to `en.json`, so `en.json` repeats the Slovak `entity` section of `sk.json`; keep the two equal. External statistics aren't translated at all, so their names are Slovak in `coordinator.py`. The config and options flows follow each user's own language and are translated normally.

## Contributing

1. Fork the repository
2. Create a feature branch
3. Make your changes with tests
4. Submit a pull request

User-facing changes must update the Slovak user documentation in `README.md`. Release notes go into `CHANGELOG.md` (in English) under `## Version X.Y.Z`, together with the `version` bump in `custom_components/sse_ezona/manifest.json`.
