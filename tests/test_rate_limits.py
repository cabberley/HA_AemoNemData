"""How often the coordinator calls AEMO's dashboard (issues #33 and #34)."""

import random
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock, patch

from aiohttp import ClientSession
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from custom_components.aemo_nem.const import STATES
from custom_components.aemo_nem.coordinator import AemoNemUpdateCoordinator


START = datetime(2026, 12, 24, 14, 0, tzinfo=timezone(timedelta(hours=10)))
REGIONS = ("NSW1", "QLD1", "SA1", "TAS1", "VIC1")


def published(moment, delay=timedelta(seconds=10)):
    """Dashboard data as AEMO would serve it at `moment`: the latest price is for
    the interval that started at least `delay` ago, labelled with its end time."""
    seen = moment - delay
    latest = seen - timedelta(minutes=seen.minute % 5, seconds=seen.second,
                              microseconds=seen.microsecond) + timedelta(minutes=5)
    return {
        "current_30min_forecast": {region: {"settlement_date": latest} for region in REGIONS},
        "current_price_window": {
            region: {
                f"period_{index}": {"settlement_date": latest if index == 1 else None}
                for index in range(1, 7)
            }
            for region in REGIONS
        },
    }


class FetchTimingTests(unittest.IsolatedAsyncioTestCase):
    async def coordinator(self, polling_seconds):
        config_dir = tempfile.TemporaryDirectory()
        self.addCleanup(config_dir.cleanup)
        hass = HomeAssistant(config_dir.name)
        session = ClientSession()
        self.addAsyncCleanup(session.close)
        entry = Mock(spec=ConfigEntry, data={"au_states": STATES},
                     options={"polling_interval": polling_seconds}, entry_id="timing")
        with patch("custom_components.aemo_nem.coordinator.async_get_clientsession",
                   return_value=session):
            coordinator = AemoNemUpdateCoordinator(hass, entry)
        self.addAsyncCleanup(coordinator.async_shutdown)
        return coordinator

    async def poll(self, coordinator, times, serve=published):
        """Poll at each time in turn and return the times at which AEMO was called."""
        calls = []
        with patch("custom_components.aemo_nem.coordinator.datetime") as clock:
            async def fetch(states):
                calls.append(clock.now.return_value)
                return serve(clock.now.return_value)
            with patch.object(coordinator.client, "get_aemo_data", AsyncMock(side_effect=fetch)):
                for moment in times:
                    clock.now.return_value = moment
                    coordinator.data = await coordinator._async_update_data()
        return calls

    async def test_one_minute_polling_fetches_once_per_interval(self):
        coordinator = await self.coordinator(60)
        times = [START + timedelta(minutes=m, seconds=20) for m in range(30)]
        calls = await self.poll(coordinator, times)
        self.assertEqual(len(calls), 6)  # 30 minutes, six 5-minute intervals
        self.assertEqual({moment.minute % 5 for moment in calls}, {0})

    async def test_polls_just_after_the_interval_starts_wait_for_the_price(self):
        coordinator = await self.coordinator(60)
        times = [START + timedelta(minutes=m, seconds=3) for m in range(30)]
        calls = await self.poll(coordinator, times)
        # The first poll fetches because there is no data yet, and gets the previous
        # interval's price, so minute 1 tries again. After that the poll 3 seconds
        # into each interval waits for the one a minute later.
        self.assertEqual([moment.minute % 5 for moment in calls], [0] + [1] * 6)

    async def test_five_minute_polling_keeps_fetching_whatever_the_minute(self):
        for offset in (timedelta(seconds=3), timedelta(minutes=2, seconds=30),
                       timedelta(minutes=4, seconds=59)):
            with self.subTest(offset=offset):
                coordinator = await self.coordinator(300)
                times = [START + offset + timedelta(minutes=5 * i) for i in range(12)]
                calls = await self.poll(coordinator, times)
                self.assertEqual(calls, times)

    async def test_polling_just_under_five_minutes_never_goes_long_without_a_fetch(self):
        for seconds in (290, 295, 299):
            for offset in range(0, 300, 1):
                with self.subTest(seconds=seconds, offset=offset):
                    coordinator = await self.coordinator(seconds)
                    times = [START + timedelta(seconds=offset + seconds * i) for i in range(80)]
                    calls = await self.poll(coordinator, times)
                    gaps = [(b - a).total_seconds() for a, b in zip(calls, calls[1:])]
                    self.assertLessEqual(max(gaps), 2 * seconds)

    async def test_a_late_price_gets_one_more_try_in_the_same_interval(self):
        coordinator = await self.coordinator(60)
        late = lambda moment: published(moment, delay=timedelta(minutes=1, seconds=30))
        times = [START + timedelta(minutes=m, seconds=20) for m in range(10)]
        calls = await self.poll(coordinator, times, serve=late)
        # Each interval: minute 0 gets the previous price, minute 1 tries again
        # (and with this delay still gets it), then no more until the next interval.
        self.assertEqual([moment.minute % 5 for moment in calls], [0, 1, 0, 1])

    async def test_a_price_published_on_time_is_not_fetched_again(self):
        coordinator = await self.coordinator(15)
        times = [START + timedelta(seconds=15 * i) for i in range(40)]  # 10 minutes
        calls = await self.poll(coordinator, times)
        # The first poll at 0 s (no data yet) gets the previous interval's price,
        # so a minute later is the second and last try in that interval. In the
        # next interval the poll at 0 s waits for the one at 15 s.
        self.assertEqual([(m.minute, m.second) for m in calls], [(0, 0), (1, 0), (5, 15)])

    async def test_fifteen_second_polling_catches_a_price_published_45_seconds_late(self):
        coordinator = await self.coordinator(15)  # the default for new installs
        late = lambda moment: published(moment, delay=timedelta(seconds=45))
        times = [START + timedelta(seconds=5 + 15 * i) for i in range(80)]  # 20 minutes
        calls = await self.poll(coordinator, times, serve=late)
        # One fetch at 20 s gets the old price, the retry a minute later gets the new one.
        self.assertEqual([(m.minute % 5, m.second) for m in calls], [(0, 5), (1, 5)] + [(0, 20), (1, 20)] * 3)

    async def test_a_region_still_on_the_previous_price_gets_the_retry(self):
        coordinator = await self.coordinator(60)
        def one_late(moment):
            data = published(moment)
            data["current_30min_forecast"]["SA1"]["settlement_date"] -= timedelta(minutes=5)
            return data
        times = [START + timedelta(minutes=m, seconds=20) for m in range(5)]
        calls = await self.poll(coordinator, times, serve=one_late)
        self.assertEqual([moment.minute for moment in calls], [0, 1])

    async def test_polling_just_under_five_minutes_with_jitter_still_fetches(self):
        rng = random.Random(34)
        for seconds in (290, 295, 299):
            for offset in range(0, 300, 7):
                with self.subTest(seconds=seconds, offset=offset):
                    coordinator = await self.coordinator(seconds)
                    times, moment = [], START + timedelta(seconds=offset)
                    for _ in range(80):  # Home Assistant's poll times drift by about a second
                        times.append(moment)
                        moment += timedelta(seconds=seconds + rng.uniform(-1, 1.5))
                    calls = await self.poll(coordinator, times)
                    gaps = [(b - a).total_seconds() for a, b in zip(calls, calls[1:])]
                    self.assertLessEqual(max(gaps), 2 * seconds + 3)

    async def test_any_failed_fetch_is_retried_on_the_next_poll(self):
        coordinator = await self.coordinator(60)
        times = [START + timedelta(minutes=m, seconds=20) for m in range(3)]
        await self.poll(coordinator, times[:1])
        calls = []
        with patch("custom_components.aemo_nem.coordinator.datetime") as clock:
            async def fetch(states):
                calls.append(clock.now.return_value)
                if len(calls) <= 2:
                    raise RuntimeError("unexpected")
                return published(clock.now.return_value)
            with patch.object(coordinator.client, "get_aemo_data", AsyncMock(side_effect=fetch)):
                for moment in (START + timedelta(minutes=m, seconds=20) for m in (5, 6, 7)):
                    clock.now.return_value = moment
                    try:
                        coordinator.data = await coordinator._async_update_data()
                    except RuntimeError:
                        pass
        # Two unexpected errors in a row must not use up the interval's fetches.
        self.assertEqual([moment.minute for moment in calls], [5, 6, 7])

    async def test_a_price_lagging_the_summary_gets_the_retry(self):
        coordinator = await self.coordinator(60)
        def price_late(moment):
            data = published(moment)
            period = data["current_price_window"]["QLD1"]["period_1"]
            period["settlement_date"] -= timedelta(minutes=5)
            return data
        times = [START + timedelta(minutes=m, seconds=20) for m in range(5)]
        calls = await self.poll(coordinator, times, serve=price_late)
        self.assertEqual([moment.minute for moment in calls], [0, 1])

    async def test_unexpected_data_is_not_fetched_again_in_the_interval(self):
        coordinator = await self.coordinator(60)
        times = [START + timedelta(minutes=m, seconds=20) for m in range(10)]
        calls = await self.poll(coordinator, times, serve=lambda moment: {})
        self.assertEqual([moment.minute for moment in calls], [0, 5])


if __name__ == "__main__":
    unittest.main()
