"""Constants for the SSE eZóna integration."""

from datetime import timedelta
from zoneinfo import ZoneInfo

DOMAIN = "sse_ezona"

# Option: IDs of the delivery points to create devices for.
CONF_DELIVERY_POINTS = "delivery_points"
# Option: per delivery point ID, whether the energy aid applies.
CONF_ENERGY_AID = "energy_aid"
ENERGY_AID_AUTO = "auto"  # as eZóna says (``stateGrant.available``)
ENERGY_AID_ON = "on"
ENERGY_AID_OFF = "off"
ENERGY_AID_MODES = (ENERGY_AID_AUTO, ENERGY_AID_ON, ENERGY_AID_OFF)
# Advanced option: the aid in €/MWh excl. VAT instead of the built-in amount.
CONF_ENERGY_AID_AMOUNT = "energy_aid_amount"
# Option: IDs of the delivery points whose 15-minute profile data is imported
# into long-term statistics. Off by default.
CONF_PROFILE_IMPORT = "profile_import"
# Option: per two-rate delivery point ID, its high tariff (VT) hours as text,
# e.g. "00:00-02:00, 10:00-11:00". eZóna doesn't know them; without them, the
# import's cost uses a blended VT/NT price.
CONF_VT_HOURS = "vt_hours"

# Standard high tariff hours by distributor (``distribution.distrCompany``) and
# distribution tariff (``distribution.distrTariff.description``), for IMS
# meters (``meteringType`` ``profile_a``), which no HDO signal switches.
# Distributors don't publish them. SSD gave the D5 hours by e-mail on
# 2026-12-02, every day of the week. Add a tariff only from such a source.
METERING_TYPE_IMS = "profile_a"
STANDARD_VT_HOURS = {
    (
        "Stredoslovenská distribučná, a.s.",
        "D5",
    ): "00:00-02:00, 10:00-11:00, 15:00-16:00",
}

MANUFACTURER = "Stredoslovenská energetika, a.s."
MODEL = "Odberné miesto elektriny"

COMMODITY_ELECTRICITY = "ELECTRICITY"

# Prices and billing data change rarely, and every fetch logs in, which can
# log the user out of eZóna in the browser. Once a day is enough.
UPDATE_INTERVAL = timedelta(hours=24)

# When Home Assistant starts with saved data older than ``UPDATE_INTERVAL``,
# the fetch runs this long after the start, and again at the second interval
# until it succeeds.
STALE_START_DELAY = timedelta(minutes=1)
STALE_START_RETRY_INTERVAL = timedelta(minutes=15)

# Yesterday's profile data appears in eZóna at an unknown time of day. When
# the daily fetch doesn't find it, and again after midnight, only the profile
# data is fetched again, at this interval, until it arrives: at most this many
# times a day (in ``PROFILE_TZ``), whatever started the retries.
PROFILE_RETRY_INTERVAL = timedelta(hours=3)
PROFILE_RETRIES = 4

# Settlement invoices are issued yearly, so look back a little over a year to
# always see the latest one. The gateway accepts this range for invoices.
INVOICE_LOOKBACK = timedelta(days=400)
# Earlier windows to try when a point has no settlement in the latest one,
# e.g. after a longer billing period.
INVOICE_LOOKBACK_WINDOWS = 3

# Used when an invoice doesn't give a usable VAT ratio.
DEFAULT_VAT_RATE = 0.19

# Price bands as eZóna names them: high tariff, low tariff, single rate.
PRICE_BANDS = ("VT", "NT", "JT")
MONTHLY_FEE_PRICE_NAME = "Mesačná platba"

# The targeted energy aid (adresná energopomoc) lowers the supply price of
# eligible households by this much per year, in €/MWh excl. VAT, the same for
# every tariff. Act No. 260/2025 Coll. for 2026. A year missing here has no
# aid. eZóna's prices don't include it; its amount is in no response.
ENERGY_AID_EUR_PER_MWH = {2026: 31.24}

STORAGE_VERSION = 1

# eZóna lists this in a point's ``enabledOperations`` when it has profile data.
OPERATION_PROFILE_DATA = "PROFILE_DATA"
# Profile data times are Slovak wall-clock times without an offset.
PROFILE_TZ = ZoneInfo("Europe/Bratislava")
# A range of up to 31 days (inclusive) returns the preliminary series
# (``preConsumption``) of the current month; a longer one returns only the
# final series (``consumption``) up to the end of the previous month.
PROFILE_SHORT_MAX_DAYS = 31
# How far back the first import reaches for final data.
PROFILE_BACKFILL_DAYS = 365
# The gateway's firewall rejects ranges ending more than about two months
# ago, whatever their length, while a range ending today may reach back years.
# So the final series is fetched as one range ending today.
