"""Fetch and combine eZóna data once a day.

Prices
------
eZóna has no field with the current end price. It has two halves of it:

- the delivery point's contract *supply* price per band (``merchant.price``,
  €/MWh excl. VAT), which is current but excludes distribution and the
  regulated charges, and
- the end prices on the latest settlement invoice (``endPrices``, €/kWh incl.
  VAT), which are complete but only as current as that invoice.

So the end price is rebuilt as ``(supply − aid + regulated) × (1 + VAT)``,
where the regulated part (distribution, losses, system charges, nuclear fund)
is ``endPrice / (1 + VAT) − supply`` taken when a new invoice is first seen
and stored. A later supply price change then shows up the next day, while the
regulated part follows with the next invoice.

Neither half includes the targeted energy aid, which lowers the supply price
of eligible households (``ENERGY_AID_EUR_PER_MWH``). eZóna says whether a point
is eligible (``general.stateGrant.available``) but not by how much, so the
amount comes from the built-in table, and the user can override both.

Consumption
-----------
For points where the user turns it on, the 15-minute profile data is imported
into long-term statistics (see ``profile`` and ``statistics``). Each day two
kinds of range are fetched: a 31-day one for the preliminary series and a
longer one for the final series, which replaces the preliminary days. The days
are archived, and the hours are rewritten from the start of the 31-day range,
or from an earlier day that changed.

The cost of each hour is written next to it. eZóna doesn't say which hours
are high tariff. If the user entered them for a point, each hour gets the VT
or NT price. Otherwise it is priced like ``ssd_ims`` does: a two-rate hour costs
``share × VT + (1 − share) × NT``, where ``share`` is the VT part of the billed
consumption of the settlement period the hour falls in (the latest period for
hours after it). The prices are the hourly means of this integration's own
price sensors from long-term statistics, so a price change applies from its
hour on; before the first recorded hour, the earliest known price applies.

Startup
-------
The result of each daily fetch is saved. When Home Assistant starts, the
sensors come from it without a login, and the next fetch keeps its time (see
``SseEzonaCoordinator.async_restore``).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import (
    async_call_later,
    async_track_point_in_utc_time,
)
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.loader import async_get_integration
from homeassistant.util import dt as dt_util

from .api import (
    SseEzonaApi,
    SseEzonaAuthError,
    SseEzonaConnectionError,
    SseEzonaError,
    SseEzonaUnsupportedLoginError,
)
from .const import (
    COMMODITY_ELECTRICITY,
    CONF_DELIVERY_POINTS,
    CONF_ENERGY_AID,
    CONF_ENERGY_AID_AMOUNT,
    CONF_PROFILE_IMPORT,
    CONF_VT_HOURS,
    DEFAULT_VAT_RATE,
    DOMAIN,
    ENERGY_AID_AUTO,
    ENERGY_AID_EUR_PER_MWH,
    ENERGY_AID_ON,
    INVOICE_LOOKBACK,
    INVOICE_LOOKBACK_WINDOWS,
    METERING_TYPE_IMS,
    MONTHLY_FEE_PRICE_NAME,
    OPERATION_PROFILE_DATA,
    PRICE_BANDS,
    PROFILE_BACKFILL_DAYS,
    PROFILE_RETRIES,
    PROFILE_RETRY_INTERVAL,
    PROFILE_SHORT_MAX_DAYS,
    PROFILE_TZ,
    STALE_START_DELAY,
    STALE_START_RETRY_INTERVAL,
    STANDARD_VT_HOURS,
    STORAGE_VERSION,
    UPDATE_INTERVAL,
)
from .profile import (
    PriceHistory,
    merge_days,
    parse_profile,
    parse_vt_hours,
    vt_share_at,
)
from .statistics import (
    async_import,
    async_import_cost,
    async_price_points,
    statistic_id,
)

_LOGGER = logging.getLogger(__name__)

PRICE_DECIMALS = 6

# Bands of the consumption endpoint, as the price bands name them.
CONSUMPTION_BANDS = {"highTariff": "VT", "lowTariff": "NT", "oneTariff": "JT"}
ENERGY_UNIT_KWH = {"kwh": 1.0, "mwh": 1000.0}


@dataclass
class Invoice:
    """A settlement invoice of one delivery point."""

    id: str
    issue_date: date | None
    due_date: date | None
    period_from: date | None
    period_to: date | None
    total: float | None
    balance: float | None
    paid: bool | None
    vat_rate: float
    end_prices: dict[str, float]
    monthly_fee: float | None


@dataclass
class BilledConsumption:
    """The consumption billed for one settlement period, in kWh."""

    period_from: date | None
    period_to: date | None
    bands: dict[str, float]
    total: float | None


@dataclass
class ProfileStatus:
    """What the profile archive of one delivery point holds."""

    days: int
    final_days: int
    first_day: date | None
    last_day: date | None


@dataclass
class Price:
    """The end price of one band, incl. VAT."""

    value: float
    # When the price took effect; ``None`` until a change has been observed.
    valid_from: datetime | None
    supply: float
    regulated: float
    vat_rate: float
    invoice_id: str | None
    # The energy aid subtracted, €/MWh excl. VAT; 0 without aid.
    energy_aid: float = 0.0
    # The end price before the aid, incl. VAT.
    value_without_aid: float | None = None


@dataclass
class DeliveryPoint:
    """Data of one electricity delivery point."""

    id: str
    eic: str | None
    name: str | None
    tariff: str | None
    product: str | None
    owed_amount: float | None
    advance_payment: float | None
    advance_frequency: str | None
    supply_prices: dict[str, float] = field(default_factory=dict)
    # Whether eZóna lists the point as eligible for the energy aid; ``None``
    # if it doesn't say.
    energy_aid_eligible: bool | None = None
    # The date of that classification ("Adresná energopomoc podľa zaradenia
    # k"), not an expiry date.
    energy_aid_classified_on: date | None = None
    invoice: Invoice | None = None
    billed_consumption: BilledConsumption | None = None
    prices: dict[str, Price] = field(default_factory=dict)
    # Whether eZóna offers 15-minute profile data for the point.
    profile_data: bool = False
    # Distributor, distribution tariff (e.g. "D5") and metering type.
    distributor: str | None = None
    distribution_tariff: str | None = None
    metering_type: str | None = None
    # ``(from, to, VT share)`` of each billed settlement period, by date.
    tariff_mix: list[tuple[date, date, float | None]] = field(default_factory=list)
    # Set when the profile import is on for the point.
    profile: ProfileStatus | None = None


@dataclass
class AccountData:
    """Everything fetched in one update."""

    # The selected delivery points with their data.
    delivery_points: dict[str, DeliveryPoint]
    # All electricity delivery points of the account, ID to label, for
    # changing the selection.
    available: dict[str, str]


def _jsonable(obj: Any) -> Any:
    """Return ``obj`` with dates as ISO strings and tuples as lists."""
    if isinstance(obj, dict):
        return {key: _jsonable(value) for key, value in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(value) for value in obj]
    if isinstance(obj, date):
        return obj.isoformat()
    return obj


def account_to_dict(data: AccountData) -> dict[str, Any]:
    """Return the data in a form that JSON can store.

    Without the profile status, which comes from the profile archive.
    """
    raw = _jsonable(asdict(data))
    for point in raw["delivery_points"].values():
        del point["profile"]
    return raw


def account_from_dict(raw: dict[str, Any]) -> AccountData:
    """Return the data stored by ``account_to_dict``."""

    def with_dates(item: dict[str, Any], *keys: str) -> dict[str, Any]:
        return {**item, **{key: _date(item[key]) for key in keys}}

    points: dict[str, DeliveryPoint] = {}
    for point_id, stored in raw["delivery_points"].items():
        point = with_dates(stored, "energy_aid_classified_on")
        if (invoice := point["invoice"]) is not None:
            point["invoice"] = Invoice(
                **with_dates(
                    invoice, "issue_date", "due_date", "period_from", "period_to"
                )
            )
        if (billed := point["billed_consumption"]) is not None:
            point["billed_consumption"] = BilledConsumption(
                **with_dates(billed, "period_from", "period_to")
            )
        point["prices"] = {
            band: Price(
                **{
                    **price,
                    "valid_from": dt_util.parse_datetime(price["valid_from"] or ""),
                }
            )
            for band, price in point["prices"].items()
        }
        point["tariff_mix"] = [
            (date.fromisoformat(first), date.fromisoformat(last), share)
            for first, last, share in point["tariff_mix"]
        ]
        points[point_id] = DeliveryPoint(**point)
    return AccountData(delivery_points=points, available=raw["available"])


def account_stores(
    hass: HomeAssistant, entry_id: str
) -> tuple[Store[dict[str, Any]], Store[dict[str, Any]]]:
    """Return the stores of an entry: its state and its profile archive.

    The archive is kept apart: it grows, the rest changes daily.
    """
    return (
        Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}"),
        Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}.profile"),
    )


def point_label(raw: dict[str, Any]) -> str:
    """Return how a delivery point from ``user/v1/info`` is shown to the user."""
    name, eic = raw.get("name"), raw.get("eic") or raw.get("id")
    return f"{name} ({eic})" if name else str(eic)


def electricity_points(info: dict[str, Any]) -> list[dict[str, Any]]:
    """Return the electricity delivery points from ``user/v1/info``."""
    return [
        raw
        for raw in info.get("deliveryPoints") or []
        if raw.get("commodityType") == COMMODITY_ELECTRICITY and raw.get("id")
    ]


def _value(obj: Any, *path: str) -> Any:
    """Follow ``path`` through nested dicts; ``None`` if any step is missing."""
    for key in path:
        if not isinstance(obj, dict):
            return None
        obj = obj.get(key)
    return obj


def _float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _date(value: Any) -> date | None:
    if not isinstance(value, str):
        return None
    return dt_util.parse_date(value[:10])


def parse_supply_prices(detail: dict[str, Any]) -> dict[str, float]:
    """Return the contract supply price per band in €/MWh excl. VAT."""
    prices: dict[str, float] = {}
    for item in _value(detail, "merchant", "price") or []:
        band = str(item.get("remark1") or "").strip().rstrip(":").upper()
        value = _float(item.get("value"))
        if band in PRICE_BANDS and value is not None:
            prices[band] = value
    return prices


def _kwh(item: Any) -> float | None:
    """Return an ``{"value", "unit"}`` energy amount in kWh."""
    value = _float(_value(item, "value"))
    factor = ENERGY_UNIT_KWH.get(str(_value(item, "unit") or "").lower())
    if value is None or factor is None:
        return None
    return round(value * factor, 3)


def parse_consumption(data: dict[str, Any] | None) -> BilledConsumption | None:
    """Return the latest billed period from ``delivery-point/v1/{id}/consumption``.

    Each period is one settlement: ``highTariff``/``lowTariff`` for two-rate
    points, ``oneTariff`` for single rate.
    """
    periods = [
        item
        for item in (data or {}).get("consumption") or []
        if isinstance(item, dict) and isinstance(item.get("electricity"), dict)
    ]
    if not periods:
        return None
    latest = max(periods, key=lambda item: str(item.get("periodTo") or ""))
    electricity = latest["electricity"]
    bands = {
        band: kwh
        for key, band in CONSUMPTION_BANDS.items()
        if (kwh := _kwh(electricity.get(key))) is not None
    }
    return BilledConsumption(
        period_from=_date(latest.get("periodFrom")),
        period_to=_date(latest.get("periodTo")),
        bands=bands,
        total=_kwh(electricity.get("total")),
    )


def has_profile_data(consumption: dict[str, Any] | None) -> bool:
    """Return whether ``enabledOperations`` offers profile data."""
    operations = (consumption or {}).get("enabledOperations")
    return isinstance(operations, list) and OPERATION_PROFILE_DATA in operations


def profile_status(days: dict[str, dict[str, Any]]) -> ProfileStatus:
    """Summarise a profile archive."""
    keys = list(days)
    return ProfileStatus(
        days=len(keys),
        final_days=sum(1 for day in days.values() if day.get("final")),
        first_day=_date(keys[0]) if keys else None,
        last_day=_date(keys[-1]) if keys else None,
    )


def profile_windows(
    today: date,
    archive: dict[str, dict[str, Any]],
    minimal: date | None,
    backfilled: bool = True,
) -> list[tuple[date, date]]:
    """Return the date ranges to fetch for one point.

    A short range of the last 31 days for the preliminary series, and a long
    range ending today for the final series (the firewall rejects long ranges
    ending earlier): from the first day of the month before last,
    a year back until that has been fetched once (``backfilled``), or back to
    the last archived day after a long outage. eZóna's earliest date for the
    account (``minimal``) limits how far back.
    """
    month = today.replace(day=1)
    long_from = (month - timedelta(days=1)).replace(day=1)
    long_from = (long_from - timedelta(days=1)).replace(day=1)
    if not archive or not backfilled:
        long_from = today - timedelta(days=PROFILE_BACKFILL_DAYS)
    elif (last := _date(max(archive))) is not None and last < long_from:
        long_from = max(last, today - timedelta(days=PROFILE_BACKFILL_DAYS))
    if minimal is not None:
        long_from = max(long_from, minimal)
    # Up to 31 days would return the preliminary series instead; days before
    # any data just come back empty.
    long_from = min(long_from, today - timedelta(days=PROFILE_SHORT_MAX_DAYS))
    short = (today - timedelta(days=PROFILE_SHORT_MAX_DAYS - 1), today)
    return [short, (long_from, today)]


# Names of the imported statistics. Home Assistant doesn't translate the names
# of external statistics, so, like the entity names, they follow the server
# language when written.
STATISTIC_NAMES = {
    "sk": {"consumption": "spotreba", "cost": "náklady"},
    "en": {"consumption": "consumption", "cost": "cost"},
}


def statistic_name(language: str | None, label: str, kind: str) -> str:
    """Return the name of a point's statistic in Home Assistant's language."""
    names = STATISTIC_NAMES.get((language or "").split("-")[0], STATISTIC_NAMES["en"])
    return f"SSE eZóna {label} {names[kind]}"


def standard_vt_hours(point: DeliveryPoint) -> str | None:
    """Return the distributor's standard VT hours of the point, if known."""
    if point.metering_type != METERING_TYPE_IMS:
        return None
    return STANDARD_VT_HOURS.get((point.distributor, point.distribution_tariff))


def parse_tariff_mix(
    data: dict[str, Any] | None,
) -> list[tuple[date, date, float | None]]:
    """Return the VT share of the billed consumption of each settlement period.

    ``None`` for a period without consumption; single-rate periods are left
    out, as they have no share.
    """
    mix: list[tuple[date, date, float | None]] = []
    for item in (data or {}).get("consumption") or []:
        electricity = _value(item, "electricity")
        period_from = _date(_value(item, "periodFrom"))
        period_to = _date(_value(item, "periodTo"))
        if (
            not isinstance(electricity, dict)
            or period_from is None
            or period_to is None
        ):
            continue
        vt = _kwh(electricity.get("highTariff"))
        nt = _kwh(electricity.get("lowTariff"))
        if vt is None or nt is None:
            continue
        mix.append((period_from, period_to, vt / (vt + nt) if vt + nt > 0 else None))
    return sorted(mix)


def parse_energy_aid(detail: dict[str, Any]) -> tuple[bool | None, date | None]:
    """Return eligibility for the energy aid and the classification date."""
    grant = _value(detail, "general", "stateGrant")
    if not isinstance(grant, dict):
        return None, None
    available = _value(grant, "available", "value")
    eligible = available if isinstance(available, bool) else None
    classified_on = None
    valid_till = _value(grant, "validTill", "value")
    if isinstance(valid_till, str):
        try:
            classified_on = datetime.strptime(valid_till.strip(), "%d.%m.%Y").date()
        except ValueError:
            classified_on = _date(valid_till)
    return eligible, classified_on


def energy_aid(
    point: DeliveryPoint, mode: str, year: int, amount: float | None
) -> float:
    """Return the aid for a point in €/MWh excl. VAT, 0 if it doesn't apply.

    ``mode`` is the user's choice: as eZóna says, or always on or off.
    ``amount`` overrides the built-in amount for ``year``.
    """
    if mode == ENERGY_AID_AUTO:
        applies = point.energy_aid_eligible is True
    else:
        applies = mode == ENERGY_AID_ON
    if not applies:
        return 0.0
    if amount is not None:
        return amount
    return ENERGY_AID_EUR_PER_MWH.get(year, 0.0)


def parse_invoice(invoice_id: str, detail: dict[str, Any], point_id: str) -> Invoice:
    """Return the parts of an invoice detail that concern one delivery point."""
    amount = detail.get("amount") or {}
    without_vat = _float(amount.get("amountWithoutVat"))
    vat = _float(amount.get("vat"))
    vat_rate = DEFAULT_VAT_RATE
    if without_vat and vat is not None:
        vat_rate = round(vat / without_vat, 2)

    balance = _float(amount.get("balance"))
    if balance is not None:
        # The amount is a magnitude; the type says which way it goes.
        balance = abs(balance)
        if amount.get("balanceType") == "EXCESS_PAYMENTS":
            balance = -balance

    total = _float(amount.get("amountWithVat"))
    points = detail.get("deliveryPoints") or []
    end_prices: dict[str, float] = {}
    monthly_fee = None
    for point in points:
        if point.get("id") != point_id:
            continue
        if len(points) > 1:
            # A shared invoice: the amounts above are for all its points.
            # Each point has its own amount excl. VAT; the balance after
            # advance payments exists only for the whole invoice.
            point_amount = _float(_value(point, "consumption", "amountWithoutVat"))
            total = (
                round(point_amount * (1 + vat_rate), 2)
                if point_amount is not None
                else None
            )
            balance = None
        for item in point.get("endPrices") or []:
            name = str(item.get("priceName") or "").strip()
            value = _float(item.get("priceValue"))
            if value is None:
                continue
            if name == MONTHLY_FEE_PRICE_NAME:
                monthly_fee = value
            elif name.upper() in PRICE_BANDS:
                end_prices[name.upper()] = value

    return Invoice(
        id=invoice_id,
        issue_date=_date(detail.get("issueDate")),
        due_date=_date(detail.get("dueDate")),
        period_from=_date(detail.get("dateFrom")),
        period_to=_date(detail.get("dateTo")),
        total=total,
        balance=balance,
        paid=detail.get("paid"),
        vat_rate=vat_rate,
        end_prices=end_prices,
        monthly_fee=monthly_fee,
    )


def compute_prices(
    point: DeliveryPoint, stored: dict[str, Any], now: datetime, aid: float = 0.0
) -> dict[str, Any]:
    """Set ``point.prices`` and return the updated stored state of the point.

    ``stored`` holds the regulated part per band with the invoice and VAT
    rate it was taken from, and the last published price per band with the
    time it took effect.

    The regulated part is ``endPrice / (1 + VAT) − supply``, using the supply
    price when the invoice is first seen. eZóna has no supply price as of the
    invoice date, so if the supply price changed between the invoice and the
    first time it is seen (e.g. on a fresh install), the regulated part
    absorbs that difference until the next invoice.

    ``aid`` (€/MWh excl. VAT) is subtracted from the supply price. Neither
    the invoice's end prices nor the supply price include it, so the
    regulated part doesn't depend on it.
    """
    stored = dict(stored)
    regulated: dict[str, float] = dict(stored.get("regulated") or {})
    invoice = point.invoice
    if invoice is not None and invoice.end_prices:
        if stored.get("invoice_id") != invoice.id:
            regulated = {}
            stored["invoice_id"] = invoice.id
        stored["vat_rate"] = invoice.vat_rate
        # Also fills bands whose supply price was missing on an earlier day.
        for band, end_price in invoice.end_prices.items():
            supply = point.supply_prices.get(band)
            if band not in regulated and supply is not None:
                regulated[band] = end_price * 1000 / (1 + invoice.vat_rate) - supply
        stored["regulated"] = regulated
    # Without a usable invoice, keep building on the stored regulated part.
    vat_rate = stored.get("vat_rate", DEFAULT_VAT_RATE)

    published: dict[str, Any] = dict(stored.get("prices") or {})
    point.prices = {}
    for band, regulated_part in regulated.items():
        supply = point.supply_prices.get(band)
        if supply is None:
            continue
        without_aid = round(
            (supply + regulated_part) * (1 + vat_rate) / 1000, PRICE_DECIMALS
        )
        value = round(
            (supply - aid + regulated_part) * (1 + vat_rate) / 1000, PRICE_DECIMALS
        )
        previous = published.get(band)
        if previous is None:
            # First sighting: when this price took effect is unknown.
            valid_from = None
        elif previous.get("value") != value:
            valid_from = now
        else:
            valid_from = dt_util.parse_datetime(previous.get("valid_from") or "")
        published[band] = {
            "value": value,
            "valid_from": valid_from.isoformat() if valid_from else None,
        }
        point.prices[band] = Price(
            value=value,
            valid_from=valid_from,
            supply=supply,
            regulated=regulated_part,
            vat_rate=vat_rate,
            invoice_id=stored.get("invoice_id"),
            energy_aid=aid,
            value_without_aid=without_aid,
        )
    stored["prices"] = published
    return stored


class SseEzonaCoordinator(DataUpdateCoordinator[AccountData]):
    """Log in once a day, fetch everything, log out.

    If yesterday's profile data isn't there yet, fetch only that again a few
    times: after a daily fetch that doesn't find it, and after midnight, when
    a new yesterday begins. Otherwise a daily fetch in the evening would leave
    the new day unfetched until the next evening. The retries share one
    budget per local day.
    """

    config_entry: ConfigEntry

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, api: SseEzonaApi
    ) -> None:
        """Set up the coordinator for one eZóna account."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=UPDATE_INTERVAL,
        )
        self.api = api
        self._store, self._profile_store = account_stores(hass, entry.entry_id)
        self._stored: dict[str, Any] | None = None
        self._profiles: dict[str, Any] | None = None
        # Invoice details don't change once issued.
        self._invoice_cache: dict[str, dict[str, Any]] = {}
        # eZóna allows one session per account: never log in twice at once.
        self._session_lock = asyncio.Lock()
        self._minimal: date | None = None
        # Profile retries left for the local day ``_retry_day``: one budget a
        # day, however many times a cycle starts, to keep logins down.
        self._retries_left = 0
        self._retry_day: date | None = None
        # Set when a retry's login is rejected; only a successful daily fetch
        # clears it, so rejected credentials aren't tried again and again.
        self._retry_login_rejected = False
        self._unsub_retry: CALLBACK_TYPE | None = None
        self._unsub_day: CALLBACK_TYPE | None = None
        # Set while the data comes from an outdated saved fetch.
        self._stale_start = False

    async def _async_load(self) -> None:
        """Load the stored state and the profile archive, once."""
        if self._stored is None:
            self._stored = await self._store.async_load() or {}
            retry = self._stored.get("retry") or {}
            self._retry_day = _date(retry.get("day"))
            self._retries_left = retry.get("left", 0)
            self._retry_login_rejected = retry.get("login_rejected", False)
        if self._profiles is None:
            self._profiles = await self._profile_store.async_load() or {}

    async def _async_save_state(self) -> None:
        """Save the state, with the retry budget, so a restart keeps it."""
        assert self._stored is not None
        self._stored["retry"] = {
            "day": self._retry_day.isoformat() if self._retry_day else None,
            "left": self._retries_left,
            "login_rejected": self._retry_login_rejected,
        }
        await self._store.async_save(self._stored)

    async def _async_version(self) -> str:
        """Return the version of the integration."""
        return str((await async_get_integration(self.hass, DOMAIN)).version)

    async def async_restore(self) -> bool:
        """Start from the saved result of the last daily fetch, without a login.

        The next fetch keeps its time, 24 h after the saved one; if that has
        passed, it runs shortly after the start. Returns ``False`` if there is
        nothing usable: no saved fetch, or one made with other options or by
        another version of the integration.
        """
        await self._async_load()
        assert self._stored is not None and self._profiles is not None
        saved = self._stored.get("last_fetch")
        if (
            not saved
            or saved.get("version") != await self._async_version()
            or saved.get("options") != dict(self.config_entry.options)
        ):
            return False
        try:
            data = account_from_dict(saved["data"])
            fetched = datetime.fromisoformat(saved["time"])
            age = dt_util.utcnow() - fetched
        except (AttributeError, KeyError, TypeError, ValueError) as err:
            _LOGGER.debug("Ignoring the saved data: %s", type(err).__name__)
            return False
        self._minimal = _date(saved.get("minimal"))
        for point in self._profile_points(data.delivery_points):
            state = self._profiles.get(point.id) or {}
            point.profile = profile_status(state.get("days") or {})
        self.data = data
        # Until the next fetch, which sets the usual interval again. A clock
        # behind the saved time must not postpone it.
        self._stale_start = age >= UPDATE_INTERVAL
        self.update_interval = min(
            max(UPDATE_INTERVAL - age, STALE_START_DELAY), UPDATE_INTERVAL
        )
        _LOGGER.debug("Started from data %s old", age)
        if not self._stale_start:
            # Otherwise the fetch that is about to run schedules the retries.
            self._schedule_retry(data)
        self._schedule_day_change()
        return True

    async def async_shutdown(self) -> None:
        """Cancel a pending profile retry and the day-change timer."""
        self._cancel_retry()
        if self._unsub_day is not None:
            self._unsub_day()
            self._unsub_day = None
        await super().async_shutdown()

    def _cancel_retry(self) -> None:
        if self._unsub_retry is not None:
            self._unsub_retry()
            self._unsub_retry = None

    async def _async_update_data(self) -> AccountData:
        self.update_interval = UPDATE_INTERVAL
        await self._async_load()
        assert self._stored is not None
        received: dict[str, dict[str, Any]] = {}
        self._cancel_retry()
        try:
            async with self._session_lock, self.api.logged_in_session():
                data = await self._fetch(received)
        except (SseEzonaAuthError, SseEzonaUnsupportedLoginError) as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except SseEzonaError as err:
            if self._stale_start:
                # E.g. the network isn't up yet after a power cut. Like a
                # failed setup, don't wait a day.
                raise UpdateFailed(
                    str(err), retry_after=STALE_START_RETRY_INTERVAL.total_seconds()
                ) from err
            raise UpdateFailed(str(err)) from err

        now = dt_util.utcnow()
        options = self.config_entry.options
        modes: dict[str, str] = options.get(CONF_ENERGY_AID) or {}
        amount = options.get(CONF_ENERGY_AID_AMOUNT)
        # The aid is set per calendar year.
        year = dt_util.as_local(now).year
        points_state = self._stored.setdefault("delivery_points", {})
        for point in data.delivery_points.values():
            mode = modes.get(point.id, ENERGY_AID_AUTO)
            aid = energy_aid(point, mode, year, amount)
            if (
                mode == ENERGY_AID_AUTO
                and point.energy_aid_eligible
                and amount is None
                and year not in ENERGY_AID_EUR_PER_MWH
            ):
                _LOGGER.warning(
                    "A delivery point is eligible for the energy aid, but its "
                    "amount for %s isn't known; prices are without the aid. "
                    "Set the amount in the integration's options",
                    year,
                )
            points_state[point.id] = compute_prices(
                point, points_state.get(point.id, {}), now, aid
            )
        # The prices' state is saved even if the import below fails.
        await self._async_save_state()
        await self._import_profiles(data, received)
        self._stale_start = False
        self._retry_login_rejected = False
        self._schedule_retry(data)
        self._stored["last_fetch"] = {
            "time": now.isoformat(),
            "version": await self._async_version(),
            "options": dict(options),
            "minimal": self._minimal.isoformat() if self._minimal else None,
            "data": account_to_dict(data),
        }
        await self._async_save_state()
        if self._unsub_day is None:
            self._schedule_day_change()
        return data

    def _schedule_day_change(self) -> None:
        """Call ``_async_day_changed`` at the next midnight in ``PROFILE_TZ``."""
        tomorrow = dt_util.now(PROFILE_TZ).date() + timedelta(days=1)
        midnight = datetime.combine(tomorrow, time(), PROFILE_TZ)
        self._unsub_day = async_track_point_in_utc_time(
            self.hass, self._async_day_changed, dt_util.as_utc(midnight)
        )

    @callback
    def _async_day_changed(self, _now: datetime) -> None:
        """Start the profile retries for the new yesterday."""
        self._unsub_day = None
        self._schedule_day_change()
        if not self._may_retry():
            return
        # A retry still pending from the evening keeps its time.
        if self._unsub_retry is None:
            self._schedule_retry(self.data)

    def _missing_yesterday(self, data: AccountData) -> bool:
        """Return whether a point with the import on lacks yesterday's data."""
        assert self._profiles is not None
        yesterday = (dt_util.now(PROFILE_TZ).date() - timedelta(days=1)).isoformat()
        return any(
            yesterday not in (self._profiles.get(point.id, {}).get("days") or {})
            for point in self._profile_points(data.delivery_points)
        )

    def _may_retry(self) -> bool:
        """Return whether a retry may log in.

        Not after a failed daily fetch (e.g. changed credentials) or a rejected
        retry login, until the next daily fetch succeeds.
        """
        return (
            self.data is not None
            and self.last_update_success
            and not self._retry_login_rejected
        )

    def _refill_retries(self) -> None:
        """Start a new retry budget when the local day has changed."""
        today = dt_util.now(PROFILE_TZ).date()
        if self._retry_day != today:
            self._retry_day = today
            self._retries_left = PROFILE_RETRIES

    def _schedule_retry(self, data: AccountData) -> None:
        """Fetch the profile data again later if yesterday is still missing."""
        self._cancel_retry()
        self._refill_retries()
        if self._retries_left <= 0 or not self._missing_yesterday(data):
            return
        self._unsub_retry = async_call_later(
            self.hass, PROFILE_RETRY_INTERVAL, self._start_retry
        )

    @callback
    def _start_retry(self, _now: datetime) -> None:
        """Run a retry as a task that unloading the entry cancels.

        Otherwise it could write its state over that of a reloaded entry, or
        recreate the files of a removed one.
        """
        self._unsub_retry = None
        self.config_entry.async_create_background_task(
            self.hass, self._async_retry_profiles(), f"{DOMAIN} profile retry"
        )

    async def _async_retry_profiles(self) -> None:
        """Fetch and import only the recent profile data."""
        data = self.data
        if data is None or not self._may_retry():
            return
        self._refill_retries()
        self._retries_left -= 1
        await self._async_save_state()
        received: dict[str, dict[str, Any]] = {}
        try:
            async with self._session_lock, self.api.logged_in_session():
                await self._fetch_profiles(
                    data.delivery_points, self._minimal, received, recent_only=True
                )
        except (SseEzonaAuthError, SseEzonaUnsupportedLoginError) as err:
            # The daily fetch reports it and starts the reauthentication.
            _LOGGER.debug("Profile data retry login rejected: %s", err)
            self._retry_login_rejected = True
            await self._async_save_state()
            return
        except SseEzonaError as err:
            # The daily fetch handles other errors too.
            _LOGGER.debug("Profile data retry failed: %s", err)
        else:
            await self._import_profiles(data, received)
            self.async_update_listeners()
        _LOGGER.debug(
            "Profile data retry done, yesterday %s",
            "still missing" if self._missing_yesterday(data) else "arrived",
        )
        self._schedule_retry(data)

    def _profile_points(self, points: dict[str, DeliveryPoint]) -> list[DeliveryPoint]:
        """Return the points whose profile data is to be imported."""
        enabled = self.config_entry.options.get(CONF_PROFILE_IMPORT) or []
        return [
            point
            for point_id, point in points.items()
            if point_id in enabled and point.profile_data
        ]

    async def _fetch_profiles(
        self,
        points: dict[str, DeliveryPoint],
        minimal: date | None,
        received: dict[str, dict[str, Any]],
        recent_only: bool = False,
    ) -> None:
        """Fetch the profile data of the points with the import on.

        A failed range is skipped: the rest still updates, and the next day
        fetches it again. The year back of the first import is repeated until
        all its ranges have answered. A retry (``recent_only``) asks only for
        the recent range, which brings the newest days.
        """
        assert self._profiles is not None
        today = dt_util.now(PROFILE_TZ).date()
        for point in self._profile_points(points):
            state = self._profiles.setdefault(point.id, {})
            archive = state.get("days") or {}
            backfilled = bool(state.get("backfilled"))
            windows = profile_windows(today, archive, minimal, backfilled)
            if recent_only:
                windows = windows[:1]
            failed = False
            days: dict[str, dict[str, Any]] = {}
            for first, last in windows:
                try:
                    response = await self.api.get_profile_measurement(
                        point.id, first.isoformat(), last.isoformat()
                    )
                except SseEzonaError as err:
                    _LOGGER.debug(
                        "No profile data for %s days: %s", (last - first).days + 1, err
                    )
                    failed = True
                    continue
                for key, day in parse_profile(response).items():
                    # Final days win, whichever range they came from.
                    if key not in days or day["final"]:
                        days[key] = day
            received[point.id] = days
            if not failed and not recent_only:
                state["backfilled"] = True

    async def _import_profiles(
        self, data: AccountData, received: dict[str, dict[str, Any]]
    ) -> None:
        """Archive the received days and write them into statistics."""
        assert self._profiles is not None
        today = dt_util.now(PROFILE_TZ).date()
        recent_from = (today - timedelta(days=PROFILE_SHORT_MAX_DAYS - 1)).isoformat()
        save = False
        for point in self._profile_points(data.delivery_points):
            state = self._profiles.setdefault(point.id, {})
            days, changed = merge_days(
                state.get("days") or {}, received.get(point.id) or {}
            )
            state["days"] = days
            point.profile = profile_status(days)
            # Rewrite the recent range every day, so hours lost before the
            # recorder committed them are written again.
            write_from = min(changed or recent_from, recent_from)
            label = point.name or point.eic or point.id
            written = await async_import(
                self.hass,
                statistic_id(point.eic or point.id),
                statistic_name(self.hass.config.language, label, "consumption"),
                state,
                write_from,
            )
            _LOGGER.debug("Wrote %s hours of profile data", written)
            price = await self._hourly_price(point)
            if price is not None:
                written = await async_import_cost(
                    self.hass,
                    statistic_id(point.eic or point.id, "cost"),
                    statistic_name(self.hass.config.language, label, "cost"),
                    state,
                    write_from,
                    price,
                )
                _LOGGER.debug("Wrote %s hours of profile costs", written)
            save = True
        if save:
            await self._profile_store.async_save(self._profiles)

    async def _hourly_price(
        self, point: DeliveryPoint
    ) -> Callable[[datetime, date], float | None] | None:
        """Return the €/kWh incl. VAT of an hour of the point, or ``None``.

        A two-rate point uses its VT hours from the options, else the
        distributor's standard ones for its tariff, else the VT share of the
        billed consumption. ``None`` while the point has no
        price, or for a two-rate point with neither.
        """
        registry = er.async_get(self.hass)
        histories: dict[str, PriceHistory] = {}
        for band, current in point.prices.items():
            entity_id = registry.async_get_entity_id(
                "sensor", DOMAIN, f"{point.id}_price_{band.lower()}"
            )
            points = await async_price_points(self.hass, entity_id) if entity_id else []
            histories[band] = PriceHistory(current.value, points)

        if "VT" in histories and "NT" in histories:
            vt, nt, mix = histories["VT"], histories["NT"], point.tariff_mix
            vt_text = (self.config_entry.options.get(CONF_VT_HOURS) or {}).get(
                point.id
            ) or standard_vt_hours(point)
            vt_hours = None
            if vt_text:
                try:
                    vt_hours = parse_vt_hours(vt_text)
                except ValueError:
                    _LOGGER.warning("Ignoring invalid VT hours: %s", vt_text)
            if vt_hours:

                def by_hour(hour: datetime, day: date) -> float:
                    local = hour.astimezone(PROFILE_TZ).hour
                    return (vt if local in vt_hours else nt).at(hour)

                return by_hour
            if vt_share_at(mix, dt_util.now().date()) is None:
                return None

            def blended(hour: datetime, day: date) -> float | None:
                share = vt_share_at(mix, day)
                if share is None:
                    return None
                return share * vt.at(hour) + (1 - share) * nt.at(hour)

            return blended
        if len(histories) == 1:
            (single,) = histories.values()
            return lambda hour, day: single.at(hour)
        return None

    async def _fetch(self, received: dict[str, dict[str, Any]]) -> AccountData:
        api = self.api
        info = await api.get_user_info()
        available = electricity_points(info)
        selected = self.config_entry.options.get(CONF_DELIVERY_POINTS)
        wanted = [raw for raw in available if selected is None or raw["id"] in selected]
        # One access token serves parallel requests, and the portal is slow.
        fetched = await asyncio.gather(
            *(
                asyncio.gather(
                    api.get_delivery_point(raw["id"]),
                    api.get_delivery_point_info(raw["id"]),
                    self._consumption(raw["id"]),
                )
                for raw in wanted
            )
        )
        points: dict[str, DeliveryPoint] = {}
        for raw, (detail, point_info, consumption) in zip(wanted, fetched, strict=True):
            point_id = raw["id"]
            points[point_id] = DeliveryPoint(
                id=point_id,
                eic=raw.get("eic"),
                name=raw.get("name"),
                tariff=point_info.get("tariff"),
                product=_value(detail, "merchant", "productName", "value"),
                owed_amount=_float(_value(point_info, "owedAmount", "value")),
                advance_payment=_float(
                    _value(point_info, "advancedPayment", "amount", "value")
                ),
                advance_frequency=_value(point_info, "advancedPayment", "frequency"),
                supply_prices=parse_supply_prices(detail),
                billed_consumption=parse_consumption(consumption),
                profile_data=has_profile_data(consumption),
                tariff_mix=parse_tariff_mix(consumption),
                distributor=_value(detail, "distribution", "distrCompany", "value"),
                distribution_tariff=_value(
                    detail, "distribution", "distrTariff", "description"
                ),
                metering_type=_value(detail, "distribution", "meteringType", "value"),
            )
            (
                points[point_id].energy_aid_eligible,
                points[point_id].energy_aid_classified_on,
            ) = parse_energy_aid(detail)

        await self._attach_invoices(points)
        minimal = _date(
            _value(info, "parameters", "consumption", "filterMinimalDateFrom")
        )
        self._minimal = minimal
        await self._fetch_profiles(points, minimal, received)
        return AccountData(
            delivery_points=points,
            available={raw["id"]: point_label(raw) for raw in available},
        )

    async def _consumption(self, point_id: str) -> dict[str, Any] | None:
        """Fetch the billed consumption; without it, the rest still updates."""
        try:
            return await self.api.get_consumption(point_id)
        except SseEzonaConnectionError as err:
            _LOGGER.debug("No billed consumption: %s", err)
            return None

    async def _attach_invoices(self, points: dict[str, DeliveryPoint]) -> None:
        """Give each delivery point its latest settlement invoice.

        The gateway rejects long date ranges, so look back one window at a
        time and stop as soon as every point has an invoice.
        """
        missing = set(points)
        period_to = dt_util.now().date()
        for _ in range(INVOICE_LOOKBACK_WINDOWS):
            if not missing:
                return
            period_from = period_to - INVOICE_LOOKBACK
            listing = await self.api.get_invoices(
                COMMODITY_ELECTRICITY, period_from.isoformat(), period_to.isoformat()
            )
            settlements = [
                item
                for item in (listing or {}).get("invoices") or []
                if str(item.get("type", "")).endswith("SETTLEMENT_INVOICE")
                and item.get("id")
            ]
            # The listing doesn't say which delivery point an invoice is for;
            # the detail does. Walk from the newest.
            settlements.sort(key=lambda item: item.get("issueDate") or "", reverse=True)
            for item in settlements:
                if not missing:
                    return
                invoice_id = item["id"]
                detail = self._invoice_cache.get(invoice_id)
                if detail is None:
                    detail = await self.api.get_invoice(invoice_id)
                    self._invoice_cache[invoice_id] = detail
                for point_ref in detail.get("deliveryPoints") or []:
                    point_id = point_ref.get("id")
                    if point_id in missing:
                        points[point_id].invoice = parse_invoice(
                            invoice_id, detail, point_id
                        )
                        missing.discard(point_id)
            period_to = period_from - timedelta(days=1)
