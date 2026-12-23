# Changelog

## Version 0.5.2

- **Bug fix**: The integration no longer slows down the start of Home Assistant. Until now every start waited for a login and the whole daily fetch (about 11 seconds). Now the sensors start from the data of the last fetch, saved in Home Assistant's storage, and the next fetch keeps its time, 24 hours after the last one. If that time has passed, it runs a minute after the start. A restart therefore no longer logs in, which could log you out of eZóna in the browser. Reloading the integration, changed options, a new password and an update of the integration still fetch right away
- **Bug fix**: Restarting Home Assistant no longer resets the daily limit of 4 repeated consumption fetches
- **Bug fix**: Removing the integration also deletes its stored data

## Version 0.5.1

- **Bug fix**: After midnight, the integration now looks for the new day's consumption. Until now the retries started only after a daily fetch, and the daily fetch runs 24 hours after Home Assistant starts. If Home Assistant started in the evening, a new day appeared almost a day after eZóna published it. Now, while yesterday is missing, the recent profile data is fetched every 3 hours from midnight as well as after the daily fetch, at most 4 times a day in total, so a day has no more logins than before. Retries stop after a failed daily fetch or a rejected login until the next daily fetch succeeds (#45)

## Version 0.5.0

- **New feature**: Optional consumption import per delivery point: eZóna's 15-minute profile data becomes the hourly long-term statistic `sse_ezona:<eic>_consumption` for the Energy dashboard. Off by default; offered only for points where eZóna lists `PROFILE_DATA`. Preliminary days are replaced by final ones once eZóna provides them (not seen yet), and the first import reaches a year back (#31)
- **New feature**: The consumption import also writes an hourly cost statistic `sse_ezona:<eic>_cost` (EUR) for the Energy dashboard, priced with the end price valid in each hour. Two-rate points use high tariff hours entered in the options, else the standard hours of their distribution tariff detected from eZóna (so far SSD D5 with an IMS meter: 00:00–02:00, 10:00–11:00, 15:00–16:00, as SSD gave them), else the VT/NT mix of the billed settlement period, as SSD IMS does
- **New feature**: While yesterday's consumption is missing from eZóna, the integration fetches only the recent profile data again every 3 hours, at most 4 times after each daily fetch, so the data appears within hours of eZóna publishing it
- **Maintenance**: The integration depends on the recorder
- **Docs**: Slovak README explains the consumption import and warns about counting consumption twice with SSD IMS, with screenshots of the options and the Energy panel

## Version 0.4.1

- **Bug fix**: A delivery point missing from one eZóna response no longer loses its device, history, name and area; devices are only removed when the point is deselected in the options

## Version 0.4.0

- **New feature**: Billed consumption VT/NT or JT (kWh) of the latest settlement period per delivery point, with the period as attributes, for comparing with meter register readings (#16)
- **Maintenance**: `make docker-up` works on a fresh checkout

## Version 0.3.0

- **New feature**: Prices include the 2026 targeted energy aid (31.24 €/MWh excl. VAT) for eligible delivery points. Eligibility comes from eZóna's `stateGrant.available` and can be set per point in the options; the amount can be overridden there too. New price attributes `energy_aid`, `price_without_aid`, `energy_aid_eligible` and `energy_aid_classified_on` (#18)
- **Maintenance**: Ruff 0.17, which formats Markdown too, skips the Copilot guide
- **Docs**: Slovak README explains the energy aid and the options

## Version 0.2.0

- **New feature**: Sensors per electricity delivery point: end prices VT/NT or JT (EUR/kWh incl. VAT, with `valid_from`), monthly fee, amount due, advance payment, tariff, and total, balance and due date of the latest settlement invoice (#1). Prices don't include the 2026 energy aid yet (#18)
- **New feature**: The config flow checks the credentials, lets you pick the delivery points to add, and asks for a new password when eZóna rejects the old one; the options change the selection
- **New feature**: Diagnostics without credentials, EIC, delivery point names or invoice numbers
- **New feature**: SSE icon and logo in Home Assistant (official logo from sse.sk, with dark-theme variants)
- **Docs**: Slovak README describes the sensors and how the end price is calculated

## Version 0.1.0

- **Internal**: Repository scaffold — config flow for eZóna credentials, CI (ruff, pytest, hassfest, HACS validation, CodeQL), development tooling. No portal access yet
