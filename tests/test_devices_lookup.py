"""
test_devices_lookup.py — lookup_device uses the cached device list only
and never triggers a Tracksolid fetch.
"""
from __future__ import annotations

from unittest.mock import patch

import pytest

import services.devices as dev_svc


class TestLookupDevice:
    def test_lookup_uses_cached_only(self):
        """lookup_device must call get_devices_cached_only() — never
        get_devices() — so it doesn't block on a Tracksolid fetch when
        the cache is cold."""
        fake_devices = [{"imei": "865135061397954",
                         "deviceName": "GN 4958-22"}]
        with patch.object(dev_svc, "get_devices_cached_only",
                          return_value=fake_devices) as cached, \
             patch.object(dev_svc, "get_devices",
                          return_value=fake_devices) as live:
            result = dev_svc.lookup_device("865135061397954")
        assert result is not None
        assert result["deviceName"] == "GN 4958-22"
        assert cached.called
        assert not live.called, "lookup_device called get_devices() (Tracksolid fetch)"

    def test_lookup_returns_none_when_cache_cold(self):
        """When the cache is cold → returns None (never fetches)."""
        with patch.object(dev_svc, "get_devices_cached_only",
                          return_value=None), \
             patch.object(dev_svc, "get_devices",
                          side_effect=AssertionError("should not be called")):
            result = dev_svc.lookup_device("865135061397954")
        assert result is None

    def test_lookup_unknown_imei_returns_none(self):
        fake_devices = [{"imei": "865135061397954",
                         "deviceName": "GN 4958-22"}]
        with patch.object(dev_svc, "get_devices_cached_only",
                          return_value=fake_devices):
            result = dev_svc.lookup_device("000000000000000")
        assert result is None

    def test_lookup_empty_imei_returns_none(self):
        with patch.object(dev_svc, "get_devices_cached_only",
                          side_effect=AssertionError("should not be called")):
            assert dev_svc.lookup_device("") is None