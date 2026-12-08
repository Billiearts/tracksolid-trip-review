import logging
from jimi import api_call
from services.supabase_client import admin_client

log = logging.getLogger(__name__)

def get_live_fuel_level(imei: str) -> float | None:
    """Fetch the current fuel level in Liters for a specific IMEI via API."""
    try:
        resp = api_call("jimi.device.location.get", {"imeis": imei})
        if resp.get("code") != 0:
            return None
            
        results = resp.get("result") or []
        if not results:
            return None
            
        data = results[0]
        raw_oil = data.get("trackerOil")
        
        if not raw_oil:
            return None
            
        clean_str = str(raw_oil).replace("L", "").strip()
        if not clean_str:
            return None
            
        return float(clean_str)
        
    except ValueError:
        log.error("Failed to parse fuel string for %s", imei)
        return None
    except Exception as exc:
        log.error("Failed to fetch fuel for %s: %s", imei, exc)
        return None

def save_fuel_state(imei: str, truck_id: str, fuel_liters: float):
    """Save the fuel level to the DB so the UI can read it without API calls."""
    try:
        admin_client().table("truck_fuel_state").upsert({
            "imei": imei,
            "truck_id": truck_id,
            "fuel_liters": fuel_liters,
            "last_updated": "now()"
        }, on_conflict="imei").execute()
    except Exception:
        log.exception("Failed to save fuel state for %s", imei)

def get_stored_fuel_levels() -> dict:
    """Fetch all stored fuel levels from the DB (No API calls)."""
    out = {}
    try:
        resp = admin_client().table("truck_fuel_state").select("*").execute()
        for row in (resp.data or []):
            out[row["imei"]] = {
                "truck_id": row["truck_id"],
                "fuel_liters": row["fuel_liters"],
                "last_updated": row["last_updated"]
            }
    except Exception:
        log.exception("Failed to fetch stored fuel levels")
    return out

def get_fuel_settings() -> dict:
    # (Keep your existing code for this function exactly as it is)
    out = {
        "global_low": 50.0,
        "global_critical": 20.0,
        "global_notify_ids": [],
        "truck_settings": {}
    }
    try:
        resp = admin_client().table("fuel_settings").select("*").execute()
        for row in (resp.data or []):
            tid = row.get("truck_id")
            if tid is None:
                out["global_low"] = row.get("low_fuel_threshold_liters", 50.0)
                out["global_critical"] = row.get("critical_fuel_threshold_liters", 20.0)
                out["global_notify_ids"] = row.get("notify_user_ids") or []
            else:
                out["truck_settings"][tid] = {
                    "low": row.get("low_fuel_threshold_liters"),
                    "critical": row.get("critical_fuel_threshold_liters"),
                    "notify_user_ids": row.get("notify_user_ids") or []
                }
    except Exception:
        log.exception("Failed to fetch fuel_settings")
    return out

def save_fuel_settings(global_low: float, global_critical: float, global_notify_ids: list, overrides: dict):
    # (Keep your existing code for this function exactly as it is)
    client = admin_client()
    try:
        client.table("fuel_settings").upsert({
            "truck_id": None,
            "low_fuel_threshold_liters": global_low,
            "critical_fuel_threshold_liters": global_critical,
            "notify_user_ids": global_notify_ids,
            "updated_at": "now()"
        }, on_conflict="truck_id").execute()
    except Exception as exc:
        log.error("Failed to update global fuel settings: %s", exc)
        raise

    for truck_id, vals in overrides.items():
        try:
            client.table("fuel_settings").upsert({
                "truck_id": truck_id,
                "low_fuel_threshold_liters": vals["low"],
                "critical_fuel_threshold_liters": vals["critical"],
                "notify_user_ids": vals.get("notify_user_ids", []),
                "updated_at": "now()"
            }, on_conflict="truck_id").execute()
        except Exception as exc:
            log.error("Failed to update fuel settings for %s: %s", truck_id, exc)