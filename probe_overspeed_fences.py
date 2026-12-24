"""
probe_overspeed_alarms.py — find overspeed-typed alarms, their geoids,
and their speeds. Also compare the geoids against the Geo Fence report's
names (which the user will paste in).

Usage:
  python probe_overspeed_alarms.py
  python probe_overspeed_alarms.py <IMEI> <begin_utc> <end_utc>
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone

from jimi import fetch_alarms_chunked
from services import fleet_state


def _is_overspeed_alarm(a: dict) -> bool:
    """Overspeed-typed alarm: alertTypeId or alarmTypeName mentions it."""
    aid = (a.get("alertTypeId") or "").strip().lower()
    an  = (a.get("alarmTypeName") or "").lower()
    if aid in ("overspeed", "overspeeding", "speeding"):
        return True
    if "overspeed" in an or "over speed" in an or "speeding" in an:
        return True
    return False


def _speed(a: dict):
    for k in ("speed", "gpsSpeed", "speedValue", "speed_value"):
        v = a.get(k)
        if v is not None:
            try:
                return float(v)
            except (TypeError, ValueError):
                pass
    return None


def _parse_ts(a):
    return fleet_state._parse_ts(
        a.get("alertTime") or a.get("alarmTime")
        or a.get("alarm_time") or a.get("time") or a.get("gpsTime")
    )


def probe(imei: str, begin: datetime, end: datetime) -> dict:
    alarms = fetch_alarms_chunked(imei, begin, end) or []
    out = {
        "imei": imei,
        "begin": begin.isoformat(),
        "end": end.isoformat(),
        "total_alarms": len(alarms),
        "overspeed_alarm_count": 0,
        "overspeed_alarms": [],
        "geoids_in_overspeed_alarms": {},   # geoid -> count
        "speeds": [],
        "alert_type_ids": {},               # alertTypeId -> count (all alarms)
    }

    for a in alarms:
        aid = (a.get("alertTypeId") or "").strip().lower()
        if aid:
            out["alert_type_ids"][aid] = (
                out["alert_type_ids"].get(aid, 0) + 1
            )
        if not _is_overspeed_alarm(a):
            continue

        out["overspeed_alarm_count"] += 1
        geoid = (a.get("geoid") or a.get("fenceId") or "").strip()
        if geoid:
            out["geoids_in_overspeed_alarms"][geoid] = (
                out["geoids_in_overspeed_alarms"].get(geoid, 0) + 1
            )
        speed = _speed(a)
        if speed is not None:
            out["speeds"].append(speed)
        ts = _parse_ts(a)
        out["overspeed_alarms"].append({
            "at":          ts.isoformat() if ts else None,
            "geoid":       geoid,
            "speed":       speed,
            "alertTypeId": a.get("alertTypeId"),
            "alarmName":   a.get("alarmTypeName"),
            "lat":         a.get("lat"),
            "lng":         a.get("lng") or a.get("lon"),
        })

    # speed distribution
    s = out["speeds"]
    out["speed_stats"] = {
        "count":   len(s),
        "min":     min(s) if s else None,
        "max":     max(s) if s else None,
        "over_50": sum(1 for x in s if x > 50),
        "over_55": sum(1 for x in s if x > 55),
        "over_60": sum(1 for x in s if x > 60),
        "over_70": sum(1 for x in s if x > 70),
    }
    return out


def main(argv):
    if len(argv) >= 3:
        imeis = [argv[0]]
        begin = datetime.strptime(argv[1], "%Y-%m-%d %H:%M:%S").replace(
            tzinfo=timezone.utc)
        end   = datetime.strptime(argv[2], "%Y-%m-%d %H:%M:%S").replace(
            tzinfo=timezone.utc)
    else:
        imeis = ["865135061397954", "865135061393573"]
        end = datetime.now(timezone.utc)
        begin = end - timedelta(days=7)

    for imei in imeis:
        result = probe(imei, begin, end)
        print(json.dumps(result, indent=2, default=str))


if __name__ == "__main__":
    main(sys.argv[1:])