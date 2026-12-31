"""DataUpdateCoordinator for the Redback Tech integration."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from time import monotonic

from aemonemdata import AemoNemData
from aemonemdata.exceptions import AuthError, ClientError
#rom redbacktechpy.model import RedbackTechData


from homeassistant.config_entries import ConfigEntry

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import DOMAIN, LOGGER, POLLING_INTERVAL


FAILED_UPDATE_RETRY_INTERVAL = timedelta(minutes=5)
DISPATCH_INTERVAL = timedelta(minutes=5)
# Wait this long into an interval before fetching, if a later poll will still come
# in the same interval (the old fetch window also began 10 seconds in). In AEMO's
# dispatch files from 25 October to 28 December 2026, 93% of prices were published
# within 10 seconds of their interval starting, and all within 60 seconds.
PUBLISH_DELAY = timedelta(seconds=10)
# A second fetch in an interval is allowed only if the first returned the previous
# interval's price, and no sooner than this after it (as the old minute-1 fetch was).
RETRY_LATE_PRICE_AFTER = timedelta(minutes=1)
MAX_FETCHES_PER_INTERVAL = 2
# After a failed fetch, keep showing the last good data, marked stale, until it is
# this old (counted from the last good fetch), so one rate-limited request does not
# make every entity unavailable.
STALE_DATA_LIMIT = timedelta(minutes=15)


def interval_start(moment: datetime) -> float:
    """Return the start of the 5-minute dispatch interval holding `moment`, as a timestamp."""
    timestamp = moment.timestamp()
    return timestamp - timestamp % DISPATCH_INTERVAL.total_seconds()


class AemoNemUpdateCoordinator(DataUpdateCoordinator):
    """Aemo Nem Update Coordinator."""

    data: dict  

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialize the Aemo Nem coordinator."""
        self._au_states = entry.data["au_states"]
        self._retry_at: float | None = None
        self._last_fetch_failed = False
        self._interval: float | None = None
        self._fetches_in_interval = 0
        self._first_fetch_in_interval: float | None = None
        self._last_success_at: float | None = None
        self.stale_since: datetime | None = None
        try:
            self.client = AemoNemData(async_get_clientsession(hass))
        except (AuthError, ClientError) as error:
            raise ConfigEntryNotReady(
                f"Unable to initialize AEMO dashboard client: {error}"
            ) from error
        super().__init__(
            hass,
            LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=timedelta(seconds=entry.options[POLLING_INTERVAL]),
        )

    async def _async_update_data(self):
        """Fetch data from Aemo Nem."""
        if self._retry_at is not None and monotonic() < self._retry_at:
            return self._last_good_data_or_raise(
                UpdateFailed("Waiting to retry AEMO dashboard data after a failed update"))
        time_now = datetime.now()
        if self._fetch_due(time_now):
            start = interval_start(time_now)
            if start != self._interval:
                self._interval, self._fetches_in_interval = start, 0
                self._first_fetch_in_interval = time_now.timestamp()
            self._fetches_in_interval += 1
            LOGGER.debug("Fetching data from Aemo Nem: %s", self._au_states)
            self._last_fetch_failed = True  # until it succeeds, whatever the error
            try:
                data = await self.client.get_aemo_data(self._au_states)
            except (AuthError, ClientError) as error:
                self._retry_at = monotonic() + FAILED_UPDATE_RETRY_INTERVAL.total_seconds()
                failure = UpdateFailed(f"Unable to update AEMO dashboard data: {error}")
                failure.__cause__ = error
                return self._last_good_data_or_raise(failure)
            self._last_fetch_failed = False
            self._retry_at = None
            self._last_success_at = monotonic()
            if self.stale_since is not None:
                LOGGER.info("AEMO dashboard data is up to date again")
            self.stale_since = None
        else:
            LOGGER.debug("Not fetching data from Aemo Nem waiting for next 5min interval to start: %s", self._au_states)
            data = self.data
        return data

    def stale_attributes(self) -> dict:
        """Entity attributes saying since when the data has been stale, if it is."""
        return {} if self.stale_since is None else {"stale_since": self.stale_since}

    def _last_good_data_or_raise(self, failure: UpdateFailed):
        """Return the last good data, marked stale, while it is recent enough."""
        if (self.data is None or self._last_success_at is None
                or monotonic() - self._last_success_at >= STALE_DATA_LIMIT.total_seconds()):
            self.stale_since = None
            raise failure
        if self.stale_since is None:
            self.stale_since = datetime.now(timezone.utc)
            LOGGER.warning("%s; showing the last good data until it is %d minutes old",
                           failure, STALE_DATA_LIMIT.total_seconds() // 60)
        return self.data

    def _fetch_due(self, time_now: datetime) -> bool:
        """Fetch once per 5-minute interval, after AEMO has published its price.

        A poll in a new interval fetches, unless it is within PUBLISH_DELAY of the
        interval starting and the next poll will also fall in this interval. A
        second fetch in the same interval happens only if the first one still
        returned the previous interval's price, at least RETRY_LATE_PRICE_AFTER
        later. With a polling interval of 5 minutes or more there may be no second
        poll in the interval, so a price published late shows on the next poll.
        """
        if self.data is None or self._last_fetch_failed:
            return True
        start = interval_start(time_now)
        if start != self._interval:
            elapsed = time_now.timestamp() - start
            # Keep a margin, as Home Assistant's poll times drift by a second or so.
            next_poll_in_interval = (elapsed + self.update_interval.total_seconds()
                                     < (DISPATCH_INTERVAL - PUBLISH_DELAY).total_seconds())
            return not (elapsed < PUBLISH_DELAY.total_seconds() and next_poll_in_interval)
        return (self._fetches_in_interval < MAX_FETCHES_PER_INTERVAL
                and time_now.timestamp() - self._first_fetch_in_interval
                >= RETRY_LATE_PRICE_AFTER.total_seconds()
                and not self._has_price_for(start))

    def _has_price_for(self, start: float) -> bool:
        """Say whether the data already holds the interval starting at `start`.

        Both sources must have it: the summary from elecSummary, and the 5-minute
        prices from cumulativePrice. AEMO labels each one with its interval's end.
        """
        end = start + DISPATCH_INTERVAL.total_seconds()
        try:
            summaries = self.data["current_30min_forecast"].values()
            windows = self.data["current_price_window"].values()
            if not all(summary["settlement_date"].timestamp() >= end for summary in summaries):
                return False
            return all(
                any(period["settlement_date"] is not None
                    and period["settlement_date"].timestamp() >= end
                    for period in window.values())
                for window in windows
            )
        except (AttributeError, KeyError, TypeError):
            return True  # unexpected shape: do not fetch again in this interval
