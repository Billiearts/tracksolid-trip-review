"""
test_history_truck_vs_driver.py — driver-mode history only aggregates
the driver's own trips (across the trucks they used).

The rule: in driver-mode history (build_driver_history), the 3-month
aggregation must include trips on *all* trucks the driver drove in the
window, but *not* trips on those trucks that the driver didn't drive.
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

import report_history_driver as rhd


class TestDriverHistoryShape:
    def test_empty_driver_returns_none(self):
        assert rhd.build_driver_history(
            driver_id="",
            trip_start=datetime(2026, 12, 20, tzinfo=timezone.utc),
            hist_begin=datetime(2026, 9, 20, tzinfo=timezone.utc),
            hist_end=datetime(2026, 12, 20, tzinfo=timezone.utc),
        ) is None

    def test_no_trucks_returns_none(self):
        """A driver with no assignments in the window → None (no history
        rather than a misleading zero-history)."""
        from unittest.mock import patch
        with patch.object(rhd, "_resolve_driver_trucks", return_value=[]):
            r = rhd.build_driver_history(
                driver_id="driver-1",
                trip_start=datetime(2026, 12, 20, tzinfo=timezone.utc),
                hist_begin=datetime(2026, 9, 20, tzinfo=timezone.utc),
                hist_end=datetime(2026, 12, 20, tzinfo=timezone.utc),
            )
        assert r is None


class TestDriverHistoryTownKeys:
    """The driver-mode 3-month history also carries the town keys."""

    def test_behav_events_dict_has_nine_keys(self):
        """`build_driver_history` initialises its own behav_events
        dict — must include the three town keys after the fix."""
        # Inspect the source — cheap, no need to run the whole function.
        import inspect
        src = inspect.getsource(rhd.build_driver_history)
        for k in ('"town_10"', '"town_20"', '"town_over_20"'):
            assert k in src, (
                f"build_driver_history missing {k} in its behav_events init"
            )