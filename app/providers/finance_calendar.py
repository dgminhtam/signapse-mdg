"""Paid Finance Calendar v1. Only complete traversals leave this adapter."""

import asyncio
import logging
import re
import time
from collections import Counter
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any

import httpx
from pydantic import SecretStr

from app.core.observability import log_event
from app.domain.economic_calendar import CalendarBatch, EconomicCalendarFetchedEvent
from app.domain.errors import ProviderUnavailableError

logger = logging.getLogger(__name__)
PROVIDER = "FINANCE_CALENDAR"
LIMIT = 500
MAX_PAGES = 10
CURRENCIES = {
    "US": "USD",
    "GB": "GBP",
    "EU": "EUR",
    "DE": "EUR",
    "FR": "EUR",
    "IT": "EUR",
    "ES": "EUR",
    "JP": "JPY",
    "CA": "CAD",
    "AU": "AUD",
    "CN": "CNY",
    "CH": "CHF",
    "NZ": "NZD",
    "NO": "NOK",
    "SE": "SEK",
    "IN": "INR",
    "HK": "HKD",
    "MY": "MYR",
    "BR": "BRL",
    "ZA": "ZAR",
    "KR": "KRW",
    "MX": "MXN",
    "SG": "SGD",
    "ID": "IDR",
    "TR": "TRY",
    "PL": "PLN",
    "TH": "THB",
    "VN": "VND",
}
type Row = dict[str, Any]


def _text(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Invalid calendar text")
    return value.strip()


def _actual(value: object, unit: object) -> str | None:
    # Check the value before appending a unit. Empty strings, dashes, N/A and
    # pending labels carry no figure. Preserve the upstream scale and precision.
    if type(value) in (int, float):
        value = str(value)
    if isinstance(value, str) and not re.match(r"^[+−-]?[.,]?[0-9]", value.strip()):
        return None
    return _figure(value, unit)


def _figure(value: object, unit: object) -> str | None:
    if value is None:
        return None
    number = _text(value)
    if not unit:
        return number
    suffix = _text(unit)
    if number.endswith(suffix):
        return number
    separator = "" if suffix.startswith("%") or suffix in {"K", "M", "B", "T"} else " "
    return number + separator + suffix


def _previous(row: Row, unit: object) -> tuple[str | None, str | None]:
    prior = _figure(row.get("prior"), unit)
    observations = row.get("observations", [])
    for obs in observations:
        if obs["role"] != "prior" or not obs.get("reference_period"):
            continue
        changes = [
            change
            for source in observations
            if source is obs
            or (obs.get("metric_id") and source.get("metric_id") == obs["metric_id"])
            for change in source.get("publisher_reported_revisions", [])
            if change["reference_period"] == obs["reference_period"]
        ]
        if len(changes) == 1:
            change = changes[0]
            return (
                _figure(change["previous_value"], change["unit"]),
                _figure(change["value"], change["unit"]),
            )
        if obs.get("source_role") == "revised_prior" and obs.get("value") == row.get("prior"):
            return None, prior
    for item in row.get("enrichment_evidence", []):
        if (
            item["role"] == "revised_prior"
            and item["value"] == row.get("prior")
            and item.get("reference_period")
            and item["reference_period"]
            == ((row.get("data_quality") or {}).get("fields", {}).get("prior") or {}).get(
                "reference_period"
            )
            and item["unit"] == unit
        ):
            return None, prior
    return prior, None


def normalize_event(
    row: Row, attribution: object, observed: datetime, *, batch: CalendarBatch | None = None
) -> EconomicCalendarFetchedEvent | None:
    currency: str | None
    crypto = row["category"] == "crypto"
    if crypto:
        symbols = {_text(a["symbol"]).upper() for a in row.get("assets", [])}
        if len(symbols) != 1 or not symbols <= {"BTC", "ETH"}:
            return None
        currency = symbols.pop()
    elif row["category"] in {
        "economic-indicators",
        "central-banks-monetary-policy",
        "central-bank-speeches",
    }:
        currency = CURRENCIES.get(row.get("country") or "")
    else:
        return None
    raw = row.get("release_at_utc")
    if raw is None or row.get("time_precision") not in {None, "minute", "second"}:
        if batch is not None:
            if row.get("status") == "cancelled":
                batch.cancelled_ids.add("fc:" + _text(row["id"]))
            else:
                batch.uncertain = True
        return None
    scheduled = datetime.fromisoformat(_text(raw))
    if scheduled.tzinfo is None:
        raise ValueError("Missing timezone")
    impact = row.get("impact")
    quality = (row.get("data_quality") or {}).get("fields", {})

    def unit(field: str) -> object:
        return (quality.get(field) or {}).get("unit") or row.get("unit")

    actual = _actual(row.get("actual"), unit("actual"))
    forecast = _figure(row.get("consensus"), unit("consensus"))
    previous, revision = _previous(row, unit("prior"))
    provenance = {
        key: row[key]
        for key in (
            "source_name",
            "source_url",
            "source_id",
            "native_id",
            "series_code",
            "period",
            "release_stage",
            "url",
            "source_license",
            "source_rights",
            "verification_url",
            "discovery_url",
            "data_stale",
            "actual_evidence",
            "status",
            "actual_status",
            "time_role",
            "observation_metric_id",
        )
        if row.get(key) is not None
    }
    provenance["attribution"] = attribution
    provenance["category"] = row["category"]
    if crypto:
        provenance["assets"] = row["assets"]
    # The ONS quality assessment is a separate publication, not a second labour release.
    provenance["excluded_reason"] = (
        "ONS_QUALITY_ASSESSMENT"
        if row["id"]
        in {"ons-2c19c86993bf550caabc", "ons-91e094466c138aed4241", "ons-e594e72e84346ab2caf8"}
        and row.get("source_url")
        == (
            "https://www.ons.gov.uk/releases/"
            "uklabourmarketstatisticsquarterlyqualityassessmentdecember2026"
        )
        else None
    )
    for obs in row.get("observations", []):
        provenance["observation_" + _text(obs["role"])] = {
            k: v
            for k, v in obs.items()
            if k.startswith("source_")
            or k in {"metric_id", "reference_period", "unit", "source_role"}
        }
    return EconomicCalendarFetchedEvent(
        calendar_type="CRYPTO" if crypto else "FOREX",
        external_event_id="fc:" + _text(row["id"]),
        name=_text(row["name"]),
        scheduled_at=scheduled.astimezone(UTC),
        currency=currency,
        impact=impact.upper() if impact in {"high", "medium", "low"} else None,
        actual=actual,
        forecast=forecast,
        previous=previous,
        revision=revision,
        actual_better_worse=None,
        revision_better_worse=None,
        provenance=provenance,
        actual_observed_at=observed if actual is not None else None,
    )


def _retry_after(header: str | None) -> float:
    if header:
        try:
            if header.isdecimal():
                return float(header)
            return max(0, (parsedate_to_datetime(header) - datetime.now(UTC)).total_seconds())
        except ValueError, TypeError, OverflowError:
            pass
    return 0


def _failure(reason: str) -> ProviderUnavailableError:
    return ProviderUnavailableError(
        "Finance Calendar unavailable.",
        provider=PROVIDER,
        operation="economic_calendar.fetch",
        failure_reason=reason,
    )


class FinanceCalendarProvider:
    def __init__(
        self,
        key: SecretStr,
        base_url: str,
        timeout: float,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._key = key
        self._url = base_url.rstrip("/") + "/calendar"
        self._timeout = timeout
        self._transport = transport
        self._resume = 0.0

    async def _request(
        self, client: httpx.AsyncClient, params: dict[str, str | int], *, changes: bool = False
    ) -> Row:
        for attempt in range(3):
            started = time.monotonic()
            status = 0
            delay = 0.0
            reason = "NETWORK"
            try:
                async with asyncio.timeout(self._timeout):
                    response = await client.get(
                        self._url.removesuffix("/calendar") + "/changes" if changes else self._url,
                        params=params,
                    )
                status = response.status_code
                if status == 200:
                    payload = response.json()
                    if not isinstance(payload, dict):
                        raise ValueError
                    return payload
                reason = f"HTTP_{status}"
                delay = _retry_after(response.headers.get("Retry-After"))
            except httpx.TransportError, TimeoutError:
                pass
            finally:
                log_event(
                    logger,
                    logging.INFO,
                    "finance_calendar_request",
                    provider=PROVIDER,
                    attempt=attempt + 1,
                    upstream_status=status,
                    provider_call_count=1,
                    upstream_operation="changes" if changes else "calendar",
                    latency_ms=round((time.monotonic() - started) * 1000, 3),
                )
            if status in {401, 402, 403}:
                self._resume = time.monotonic() + max(3600, delay)
                break
            if status == 429 or delay > 5:
                self._resume = time.monotonic() + max(delay, 60 if status == 429 else 0)
                break
            if attempt == 2 or (status and status < 500 and status != 408):
                break
            await asyncio.sleep(max(delay, 0.5 * 2**attempt))
        raise _failure(reason)

    async def has_changes(self, since: datetime) -> bool:
        """Probe for any changes. A hit triggers an authoritative full window refresh."""
        if time.monotonic() < self._resume:
            raise _failure("COOLDOWN")
        try:
            async with httpx.AsyncClient(
                headers={"X-API-Key": self._key.get_secret_value().strip()},
                transport=self._transport,
                timeout=self._timeout,
            ) as client:
                data = await self._request(
                    client,
                    {
                        "since": since.astimezone(UTC).isoformat(timespec="seconds"),
                        "fields": "actual,consensus,prior,release_at_utc,date,status",
                        "limit": 1,
                    },
                    changes=True,
                )
            if type(data.get("total")) is int and data["total"] >= 0:
                return bool(data["total"])
        except ValueError, TypeError:
            pass
        raise _failure("INVALID_RESPONSE")

    async def fetch_events(
        self, calendar_type: str, start: datetime, end: datetime
    ) -> list[EconomicCalendarFetchedEvent]:
        # One macro-window request also carries crypto. No second upstream traversal.
        if calendar_type != "FOREX":
            raise ValueError("Only FOREX is supported")
        if time.monotonic() < self._resume:
            raise _failure("COOLDOWN")
        try:
            async with httpx.AsyncClient(
                headers={"X-API-Key": self._key.get_secret_value().strip()},
                transport=self._transport,
                timeout=self._timeout,
                follow_redirects=False,
            ) as client:
                return await self._pages(client, start, end)
        except ValueError, TypeError, KeyError, AttributeError, OverflowError:
            pass
        raise _failure("INVALID_RESPONSE")

    async def _pages(
        self, client: httpx.AsyncClient, start: datetime, end: datetime
    ) -> list[EconomicCalendarFetchedEvent]:
        # Publisher dates may differ from UTC dates on either side of midnight.
        lower = (start - timedelta(days=1)).date().isoformat()
        upper = end.date().isoformat()
        seen: set[str] = set()
        events = CalendarBatch()
        missing: Counter[str] = Counter()
        total = None
        for page in range(1, MAX_PAGES + 1):
            data = await self._request(
                client, {"from": lower, "to": upper, "limit": LIMIT, "offset": len(seen)}
            )
            observed = datetime.now(UTC)
            rows = data["events"]
            if (
                not isinstance(rows, list)
                or not 0 < len(rows) <= LIMIT
                or type(data["count"]) is not int
                or data["count"] != len(rows)
                or type(data["total"]) is not int
                or (total is not None and total != data["total"])
                or data["total"] > LIMIT * MAX_PAGES
                or len(seen) + len(rows) > data["total"]
                or data["from"] != lower
                or data["to"] != upper
                or not data["attribution"]
            ):
                raise ValueError
            total = data["total"]
            for row in rows:
                identifier = _text(row["id"])
                if identifier in seen:
                    raise ValueError
                seen.add(identifier)
                event = normalize_event(row, data["attribution"], observed, batch=events)
                if event is None or not start <= event.scheduled_at < end:
                    if event is not None and row.get("status") == "cancelled":
                        events.cancelled_ids.add(event.external_event_id)
                    continue
                if row.get("data_stale") is True:
                    events.uncertain = True
                events.append(event)
                missing.update(
                    k
                    for k in ("currency", "impact", "forecast", "actual", "previous", "revision")
                    if getattr(event, k) is None
                )
            if len(seen) == total:
                log_event(
                    logger,
                    logging.INFO,
                    "finance_calendar_batch",
                    provider=PROVIDER,
                    page_count=page,
                    provider_rows=total,
                    skipped_count=total - len(events),
                    missing_fields=[f"{k}={v}" for k, v in missing.items()],
                )
                if not events and not events.cancelled_ids and not events.uncertain:
                    raise ValueError
                return events
        raise ValueError
