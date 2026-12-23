# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A Home Assistant custom integration (HACS) for the SSE customer portal eZóna (`https://ezona.sse.sk`): tariff prices and billing data for SSE electricity customers. All integration code lives in `custom_components/sse_ezona/`. Currently a scaffold: the config flow stores credentials, nothing talks to the portal yet.

It is a sibling of `baracudaz/ssd-ims` (the SSD distribution portal integration) and follows the same structure and tooling. SSE is a *supplier*; SSD/ZSD/VSD are *distributors* — they are independent, so this integration must not depend on `ssd_ims`. It exposes prices as entities; `ssd_ims` can read them through its price entity option (baracudaz/ssd-ims#33).

## Commands

```bash
make install   # create .venv and install requirements.txt (pins all dev/test deps)
make format    # ruff format .
make lint      # ruff check . --fix
make check     # format --check + lint, no auto-fix (what CI runs)
make test      # pytest tests/ -v --asyncio-mode=auto
make docker-up # Home Assistant in Docker on port 8124 (ssd-ims uses 8123)
```

`requirements.txt` is the single, pinned source of truth for dev/test dependencies; there is no `pyproject.toml`.

The test harness is `pytest-homeassistant` (published by Home Assistant core, same version as `homeassistant`; bump both together). It loads itself, so `tests/conftest.py` has no `pytest_plugins`, and `pytest.ini` must keep `addopts = -p no:respx` — without it every test fails with "httpx was already imported". The discontinued `pytest-homeassistant-custom-component` must not be installed alongside it.

`make docker-restart` keeps the cached `stable` image; to get a new Home Assistant release run `docker compose pull homeassistant && docker compose up -d homeassistant`.

## Portal API (from browser inspection)

- API base `https://ezona-zds.sse.sk/sse-gw/api/public/`, header `Authorization: Bearer <token>`.
- Login: `/sse-gw/auth/api/public/login/v1/{start,authenticate,wait,...}`. The token is opaque, valid ~2 h, no refresh token — log in fresh for each daily fetch.
- Endpoints: `user/v1/info` (delivery points), `delivery-point/v1/{id}/delivery-point-info` (tariff, advance payment, owed amount), `invoice/v1/balance?commodityType=ELECTRICITY`, `invoice/v1?periodFrom=&periodTo=&commodityType=` (invoices and advance schedules), `invoice/v1/{invoiceId}` (detail incl. `endPrices` and cost breakdown).
- Profile data: `delivery-point/v1/{id}/consumption/profile-measurement?periodFrom=&periodTo=&losses=true` (only when the point's `enabledOperations` in `delivery-point/v1/{id}/consumption` lists `PROFILE_DATA`). Values are average kW per quarter hour (kWh = value / 4), labelled with local `HH:MM`. `periodTo` is inclusive. Up to 31 days returns the preliminary `preConsumption`; longer returns only the final `consumption` up to the end of last month. `losses=false` returns nothing. A range without data returns empty lists; only a range of today alone failed (status unknown). The gateway firewall rejects any range whose `periodTo` is about two months back or more (Sep 1 rejected, Oct 31 accepted on Dec 2), even a short one; ranges ending today are accepted at any length (2 years tested). DST days not seen yet.
- Tariff: `delivery-point/v1/{id}` has `distribution.distrTariff` (`{"description": "D5", "value": "SSE_D5"}`), `distribution.distrCompany.value` (distributor name) and `distribution.meteringType.value` (`profile_a` for an IMS meter, `standard` otherwise). VT/NT hours are in no response; SSD doesn't publish them for IMS (standard D5: VT 00–02, 10–11, 15–16 daily, per SSD's e-mail of 2026-12-02).
- Gotcha: for 2026 invoices, `endPrices` can be the price *without* the targeted energy aid (31.24 €/MWh excl. VAT lower for eligible households), while the invoice PDF shows the billed price with aid.
- The portal allows one session per account; logging in from Home Assistant may log the user out of the browser.

## Conventions

- Python 3.14+ for development (pinned `homeassistant`); ruff for lint/format.
- Diagnostics must redact credentials, delivery point IDs, EIC, variable symbols, names and addresses.
- Fetch everything once a day — prices and billing data change rarely, and each login can log the user out of eZóna. The only exception: while yesterday's profile data is missing, the recent profile range alone is fetched again every 3 h, starting after each daily fetch and after each midnight, at most 4 times a day in total. A start of Home Assistant uses the saved last fetch and doesn't log in (`async_restore`); a reload fetches.
- Documentation: `README.md` is the user documentation in Slovak (the Marketplace/HACS render only `README.md`); `DEVELOPMENT.md` is the developer documentation in English. User-facing changes must update the Slovak README. Menu names in it must match the Slovak Home Assistant UI exactly (check `hass_frontend/static/translations/**/sk-*.json`); keep entity/statistic IDs, code terms and YAML unchanged. Have the user (a native speaker) proofread Slovak text. Everything else — CHANGELOG, issue templates, commits, PRs, code, this file — stays in English.
- `en.json` stays English. Entity names follow the Home Assistant server language (not the user's profile language); statistic names, which Home Assistant doesn't translate, follow it too (`STATISTIC_NAMES` in `coordinator.py`).
- `CHANGELOG.md` is maintained by hand per release under `## Version X.Y.Z` with bolded change-type prefixes (`**New feature**`, `**Bug fix**`, `**Internal**`, `**Docs**`, `**Maintenance**`). Bump `manifest.json` `"version"` alongside.
