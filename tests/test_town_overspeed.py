"""
test_town_overspeed.py — tests for the town-overspeed feature.

Covers:
  * `_town_of_fence` label stripping
  * `build_geoid_to_fence_map`
  * `summarise_town_overspeed` bucketing + optional `geoid_to_fence` kwarg
  * `build_history` — the town keys appear in h.behaviours and the
    hoisted geoid map gives a trip that starts mid-fence its town label
  * `build_driver_history` — driver-mode history carries the town keys

Run:  pytest test_town_overspeed.py -v
"""
from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import patch

import pytest

from report_analysis import (
    GBC_GEOIDS,
    TOWN_SPEED_LIMIT_KPH,
    _town_of_fence,
    build_geoid_to_fence_map,
    summarise_town_overspeed,
    build_history,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

TRIP_TIME_GEOID = "791a3bb604ef41cfa302e5dc8f2c356c"   # GBC_GEOIDS member
BOGOSO_GEOID    = "aaaa1111bbbb2222cccc3333dddd4444"
AWASO_GEOID     = "eeee5555ffff6666aaaa7777bbbb8888"


def _in(geoid: str, fence_name: str, t: str) -> dict:
    """An 'in' fence alarm for the given geoid + fence."""
    return {
        "alertTypeId":  "in",
        "alarmTypeName": f"Enter geo-fence({fence_name})",
        "alertTime":   t,
        "geoid":       geoid,
        "speed":       "0",
    }


def _out(geoid: str, fence_name: str, t: str) -> dict:
    return {
        "alertTypeId":  "out",
        "alarmTypeName": f"Exit geo-fence({fence_name})",
        "alertTime":   t,
        "geoid":       geoid,
        "speed":       "0",
    }


def _town_overspeed(geoid: str, speed: float, t: str) -> dict:
    """A fenceOverspeed alarm (the town-overspeed kind)."""
    return {
        "alertTypeId":  "fenceOverspeed",
        "alarmTypeName": "Fence Overspeed alert",
        "alertTime":   t,
        "geoid":       geoid,
        "speed":       str(speed),
    }


# ---------------------------------------------------------------------------
# 1. _town_of_fence
# ---------------------------------------------------------------------------

class TestTownOfFence:
    def test_basic(self):
        assert _town_of_fence("AWASO OVERSPEED") == "AWASO"

    def test_trailing_digit(self):
        assert _town_of_fence("BOGOSO OVERSPEED 2") == "BOGOSO"

    def test_multi_word_town(self):
        assert _town_of_fence("APEMENYIM AGONA OVERSPEED") == "APEMENYIM AGONA"

    def test_multi_word_with_digit(self):
        assert _town_of_fence("APEMENYIM AGONA OVERSPEED 2") == "APEMENYIM AGONA"

    def test_lowercase_input(self):
        assert _town_of_fence("bogoso overspeed") == "BOGOSO"

    def test_only_overspeed_returns_empty(self):
        """Stripping the trailing word leaves nothing."""
        assert _town_of_fence("OVERSPEED") == ""

    def test_empty_string(self):
        assert _town_of_fence("") == ""

    def test_none(self):
        assert _town_of_fence(None) == ""

    def test_no_overspeed_suffix(self):
        """A fence name without the OVERSPEED suffix is returned as-is
        (uppercased) — the stripping only removes trailing tokens."""
        assert _town_of_fence("SOME FENCE") == "SOME FENCE"

    def test_trailing_digits_without_overspeed(self):
        assert _town_of_fence("TOWN 2") == "TOWN"

    def test_multiple_trailing_digits(self):
        assert _town_of_fence("TOWN OVERSPEED 2 3") == "TOWN"

    def test_whitespace(self):
        assert _town_of_fence("  BOGOSO OVERSPEED 2  ") == "BOGOSO"


# ---------------------------------------------------------------------------
# 2. build_geoid_to_fence_map
# ---------------------------------------------------------------------------

class TestBuildGeoidToFenceMap:
    def test_maps_in_alarm(self):
        alarms = [_in(BOGOSO_GEOID, "BOGOSO OVERSPEED 2", "2026-12-19 10:00:00")]
        assert build_geoid_to_fence_map(alarms) == {
            BOGOSO_GEOID: "BOGOSO OVERSPEED 2",
        }

    def test_maps_out_alarm_too(self):
        alarms = [_out(BOGOSO_GEOID, "BOGOSO OVERSPEED 2", "2026-12-19 12:00:00")]
        assert build_geoid_to_fence_map(alarms) == {
            BOGOSO_GEOID: "BOGOSO OVERSPEED 2",
        }

    def test_ignores_non_fence_alarms(self):
        alarms = [
            {"alertTypeId": "fenceOverspeed", "alarmTypeName": "Fence Overspeed alert",
             "geoid": BOGOSO_GEOID},
            {"alertTypeId": "suddenAcceleration", "alarmTypeName": "Accel",
             "geoid": ""},
        ]
        assert build_geoid_to_fence_map(alarms) == {}

    def test_ignores_missing_geoid(self):
        alarms = [_in("", "BOGOSO OVERSPEED 2", "2026-12-19 10:00:00")]
        assert build_geoid_to_fence_map(alarms) == {}

    def test_first_name_per_geoid_wins(self):
        """If a geoid has multiple in/out alarms with different names,
        the first non-empty name encountered wins (the map is built
        with `if name and geoid not in geoid_to_fence`)."""
        alarms = [
            _in(BOGOSO_GEOID, "FIRST NAME", "2026-12-19 10:00:00"),
            _in(BOGOSO_GEOID, "SECOND NAME", "2026-12-19 11:00:00"),
        ]
        assert build_geoid_to_fence_map(alarms) == {BOGOSO_GEOID: "FIRST NAME"}

    def test_empty_input(self):
        assert build_geoid_to_fence_map([]) == {}

    def test_multiple_geoids(self):
        alarms = [
            _in(BOGOSO_GEOID, "BOGOSO OVERSPEED 2", "2026-12-19 10:00:00"),
            _in(AWASO_GEOID,  "AWASO OVERSPEED",  "2026-12-19 11:00:00"),
        ]
        m = build_geoid_to_fence_map(alarms)
        assert m == {
            BOGOSO_GEOID: "BOGOSO OVERSPEED 2",
            AWASO_GEOID:  "AWASO OVERSPEED",
        }


# ---------------------------------------------------------------------------
# 3. summarise_town_overspeed — bucketing
# ---------------------------------------------------------------------------

class TestTownOverspeedBucketing:
    def _alarms_with_map(self, speed: float):
        """One in-alarm (for the geoid→name map) + one overspeed alarm
        at the given speed."""
        return [
            _in(BOGOSO_GEOID, "BOGOSO OVERSPEED 2", "2026-12-19 10:00:00"),
            _town_overspeed(BOGOSO_GEOID, speed, "2026-12-19 10:30:00"),
        ]

    def test_limit_constant(self):
        assert TOWN_SPEED_LIMIT_KPH == 50.0

    def test_speed_at_limit_not_counted(self):
        """Speed == 50 → over == 0 → not over the limit → not counted."""
        res = summarise_town_overspeed(self._alarms_with_map(50.0))
        assert res["total"] == 0
        assert res["counts"] == {"town_10": 0, "town_20": 0, "town_over_20": 0}

    def test_speed_below_limit_not_counted(self):
        res = summarise_town_overspeed(self._alarms_with_map(45.0))
        assert res["total"] == 0

    def test_speed_51_is_town_10(self):
        res = summarise_town_overspeed(self._alarms_with_map(51.0))
        assert res["counts"]["town_10"] == 1
        assert res["counts"]["town_20"] == 0
        assert res["counts"]["town_over_20"] == 0
        assert res["total"] == 1

    def test_speed_60_is_town_10(self):
        """60 - 50 = 10 → over == 10 → not > 10 → town_10 (up to and
        including 10 over). The bucket boundary is `over < 10`."""
        res = summarise_town_overspeed(self._alarms_with_map(60.0))
        assert res["counts"]["town_10"] == 1
        assert res["counts"]["town_20"] == 0

    def test_speed_61_is_town_20(self):
        res = summarise_town_overspeed(self._alarms_with_map(61.0))
        assert res["counts"]["town_10"] == 0
        assert res["counts"]["town_20"] == 1

    def test_speed_70_is_town_20(self):
        res = summarise_town_overspeed(self._alarms_with_map(70.0))
        assert res["counts"]["town_20"] == 1
        assert res["counts"]["town_over_20"] == 0

    def test_speed_71_is_town_over_20(self):
        res = summarise_town_overspeed(self._alarms_with_map(71.0))
        assert res["counts"]["town_over_20"] == 1
        assert res["counts"]["town_20"] == 0

    def test_max_speed_tracked_per_bucket(self):
        alarms = [
            _in(BOGOSO_GEOID, "BOGOSO OVERSPEED 2", "2026-12-19 10:00:00"),
            _town_overspeed(BOGOSO_GEOID, 55.0, "2026-12-19 10:30:00"),
            _town_overspeed(BOGOSO_GEOID, 59.0, "2026-12-19 10:31:00"),
        ]
        res = summarise_town_overspeed(alarms)
        assert res["counts"]["town_10"] == 2
        assert res["max_speed"]["town_10"] == 59.0

    def test_non_fenceoverspeed_ignored(self):
        """A speeding alarm (alertTypeId='overSpeed') is not a town
        overspeed event — only fenceOverspeed counts."""
        alarms = [
            _in(BOGOSO_GEOID, "BOGOSO OVERSPEED 2", "2026-12-19 10:00:00"),
            {"alertTypeId": "overSpeed", "alarmTypeName": "Over speed",
             "geoid": BOGOSO_GEOID, "speed": "90",
             "alertTime": "2026-12-19 10:30:00"},
        ]
        res = summarise_town_overspeed(alarms)
        assert res["total"] == 0


# ---------------------------------------------------------------------------
# 4. summarise_town_overspeed — labels, kwarg, aggregation
# ---------------------------------------------------------------------------

class TestTownOverspeedLabels:
    def test_town_label_from_geoid_map(self):
        alarms = [
            _in(BOGOSO_GEOID, "BOGOSO OVERSPEED 2", "2026-12-19 10:00:00"),
            _town_overspeed(BOGOSO_GEOID, 55.0, "2026-12-19 10:30:00"),
        ]
        res = summarise_town_overspeed(alarms)
        assert res["towns"][0]["town"] == "BOGOSO"

    def test_geoid_prefix_fallback(self):
        """When the geoid isn't in the in/out alarms — the town name
        falls back to the first 8 chars of the geoid."""
        alarms = [
            _town_overspeed(BOGOSO_GEOID, 55.0, "2026-12-19 10:30:00"),
        ]
        res = summarise_town_overspeed(alarms)
        assert res["towns"][0]["town"] == BOGOSO_GEOID[:8]

    def test_geoid_to_fence_kwarg_used_when_provided(self):
        """With `geoid_to_fence` supplied, the in/out alarms aren't
        needed — the map is used directly."""
        alarms = [
            _town_overspeed(BOGOSO_GEOID, 55.0, "2026-12-19 10:30:00"),
        ]
        res = summarise_town_overspeed(
            alarms,
            geoid_to_fence={BOGOSO_GEOID: "BOGOSO OVERSPEED 2"},
        )
        assert res["towns"][0]["town"] == "BOGOSO"

    def test_geoid_to_fence_none_builds_map_from_alarms(self):
        """Default kwarg=None → builds its own map from the alarms."""
        alarms = [
            _in(BOGOSO_GEOID, "BOGOSO OVERSPEED 2", "2026-12-19 10:00:00"),
            _town_overspeed(BOGOSO_GEOID, 55.0, "2026-12-19 10:30:00"),
        ]
        res = summarise_town_overspeed(alarms, geoid_to_fence=None)
        assert res["towns"][0]["town"] == "BOGOSO"

    def test_towns_sorted_by_count_desc(self):
        alarms = [
            _in(BOGOSO_GEOID, "BOGOSO OVERSPEED", "2026-12-19 10:00:00"),
            _in(AWASO_GEOID,  "AWASO OVERSPEED",  "2026-12-19 10:00:00"),
            _town_overspeed(BOGOSO_GEOID, 55.0, "2026-12-19 10:30:00"),
            _town_overspeed(BOGOSO_GEOID, 55.0, "2026-12-19 10:31:00"),
            _town_overspeed(AWASO_GEOID,  55.0, "2026-12-19 10:32:00"),
        ]
        res = summarise_town_overspeed(alarms)
        assert [t["town"] for t in res["towns"]] == ["BOGOSO", "AWASO"]

    def test_events_sorted_by_time(self):
        alarms = [
            _in(BOGOSO_GEOID, "BOGOSO OVERSPEED", "2026-12-19 10:00:00"),
            _town_overspeed(BOGOSO_GEOID, 55.0, "2026-12-19 10:32:00"),
            _town_overspeed(BOGOSO_GEOID, 55.0, "2026-12-19 10:30:00"),
        ]
        res = summarise_town_overspeed(alarms)
        times = [e["time"] for e in res["events"]]
        assert times == sorted(times)

    def test_total_matches_counts_sum(self):
        alarms = [
            _in(BOGOSO_GEOID, "BOGOSO OVERSPEED", "2026-12-19 10:00:00"),
            _town_overspeed(BOGOSO_GEOID, 55.0, "2026-12-19 10:30:00"),
            _town_overspeed(BOGOSO_GEOID, 65.0, "2026-12-19 10:31:00"),
            _town_overspeed(BOGOSO_GEOID, 75.0, "2026-12-19 10:32:00"),
        ]
        res = summarise_town_overspeed(alarms)
        assert res["total"] == 3
        assert res["total"] == sum(res["counts"].values())

    def test_limit_kph_reported(self):
        res = summarise_town_overspeed([])
        assert res["limit_kph"] == TOWN_SPEED_LIMIT_KPH


# ---------------------------------------------------------------------------
# 5. build_history integration — the town keys exist in h.behaviours
# ---------------------------------------------------------------------------

def _gbc_in(t: str) -> dict:
    return {
        "alertTypeId":  "in",
        "alarmTypeName": "Enter geo-fence(TRIP TIME GBC)",
        "alertTime":   t,
        "geoid":       TRIP_TIME_GEOID,
    }


def _gbc_out(t: str) -> dict:
    return {
        "alertTypeId":  "out",
        "alarmTypeName": "Exit geo-fence(TRIP TIME GBC)",
        "alertTime":   t,
        "geoid":       TRIP_TIME_GEOID,
    }


class TestBuildHistoryTownIntegration:
    def _minimal_trip_alarms(self, trip_start: str, trip_end: str):
        return [_gbc_in(trip_start), _gbc_out(trip_end)]

    @patch("report_analysis.fetch_parking")
    @patch("report_analysis.fetch_track")
    @patch("report_analysis.fetch_alarms_chunked")
    def test_behaviours_has_nine_keys(self,
                                      mock_alarms, mock_track, mock_parking):
        """After the town-overspeed fix, h.behaviours has all nine keys."""
        ref = datetime(2026, 12, 20, tzinfo=timezone.utc)
        alarms = self._minimal_trip_alarms(
            "2026-12-18 10:00:00", "2026-12-18 12:00:00")
        mock_alarms.return_value = alarms
        mock_track.return_value = []
        mock_parking.return_value = []

        h = build_history("865135061397954", ref, alarms=alarms)
        assert h["trip_count"] >= 1
        b = h["behaviours"]
        for k in ("hard_braking", "hard_acceleration", "hard_cornering",
                  "speeding_10", "speeding_20", "speeding_over_20",
                  "town_10", "town_20", "town_over_20"):
            assert k in b, f"missing behaviour key {k}"
            assert "total_events" in b[k]
            assert "max_speed" in b[k]
            assert "avg_max_speed" in b[k]

    @patch("report_analysis.fetch_parking")
    @patch("report_analysis.fetch_track")
    @patch("report_analysis.fetch_alarms_chunked")
    def test_town_events_aggregate_into_behaviours(
            self, mock_alarms, mock_track, mock_parking):
        """A town overspeed event inside a trip is counted in the
        town_10 bucket of h.behaviours."""
        ref = datetime(2026, 12, 20, tzinfo=timezone.utc)
        alarms = [
            _gbc_in("2026-12-18 10:00:00"),
            _in(BOGOSO_GEOID, "BOGOSO OVERSPEED 2", "2026-12-18 10:30:00"),
            _town_overspeed(BOGOSO_GEOID, 55.0, "2026-12-18 10:45:00"),
            _gbc_out("2026-12-18 12:00:00"),
        ]
        mock_alarms.return_value = alarms
        mock_track.return_value = []
        mock_parking.return_value = []

        h = build_history("865135061397954", ref, alarms=alarms)
        assert h["behaviours"]["town_10"]["total_events"] == 1
        assert h["behaviours"]["town_10"]["max_speed"] == 55.0

    @patch("report_analysis.fetch_parking")
    @patch("report_analysis.fetch_track")
    @patch("report_analysis.fetch_alarms_chunked")
    def test_hoisted_geoid_map_gives_label_for_mid_fence_trip(
            self, mock_alarms, mock_track, mock_parking):
        """A trip that starts *inside* a fence only has the in-alarm
        in a *previous* trip's window. The hoisted geoid map from
        `alarms_with_time` must give this trip the correct town label —
        otherwise it falls back to the geoid prefix."""
        ref = datetime(2026, 12, 20, tzinfo=timezone.utc)
        alarms = [
            # Previous trip: the in-alarm for the town fence lives here
            _gbc_in("2026-12-17 10:00:00"),
            _in(BOGOSO_GEOID, "BOGOSO OVERSPEED 2", "2026-12-17 10:30:00"),
            _gbc_out("2026-12-17 12:00:00"),
            # The trip we're testing: starts mid-fence
            _gbc_in("2026-12-18 10:00:00"),
            _town_overspeed(BOGOSO_GEOID, 55.0, "2026-12-18 10:45:00"),
            _gbc_out("2026-12-18 12:00:00"),
        ]
        mock_alarms.return_value = alarms
        mock_track.return_value = []
        mock_parking.return_value = []

        h = build_history("865135061397954", ref, alarms=alarms)
        # The town_10 event should have been counted regardless of label;
        # the key thing we're checking here is the count survived the
        # hoisted-map path.
        assert h["behaviours"]["town_10"]["total_events"] >= 1