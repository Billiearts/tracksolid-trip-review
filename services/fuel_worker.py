import logging
from datetime import datetime, timezone
from services import fuel as fuel_svc
from services import notifications as notify_svc

log = logging.getLogger(__name__)

_last_alert_sent = {}
_ALERT_COOLDOWN_SECONDS = 4 * 60 * 60 # 4 hours

def check_single_truck_fuel(truck_id: str, imei: str):
    """Check a single truck's fuel (used by webhooks)."""
    settings = fuel_svc.get_fuel_settings()
    global_low = settings["global_low"]
    global_notify = settings["global_notify_ids"]
    truck_settings = settings["truck_settings"]

    fuel_liters = fuel_svc.get_live_fuel_level(imei)
    if fuel_liters is None:
        return
        
    # Save to DB so the UI can read it without API calls
    fuel_svc.save_fuel_state(imei, truck_id, fuel_liters)

    t_setting = truck_settings.get(truck_id, {})
    threshold = t_setting.get("low") if t_setting.get("low") is not None else global_low
    notify_ids = t_setting.get("notify_user_ids") or global_notify
    
    if fuel_liters <= threshold:
        now = datetime.now(timezone.utc)
        last_sent = _last_alert_sent.get(truck_id)
        if last_sent and (now - last_sent).total_seconds() < _ALERT_COOLDOWN_SECONDS:
            return
            
        if notify_ids:
            for uid in notify_ids:
                notify_svc.create_notification(
                    user_id=uid,
                    title="Low Fuel Alert",
                    message=f"{truck_id} is low on fuel ({fuel_liters:.1f}L remaining). Threshold is {threshold}L.",
                    link=f"/fuel/"
                )
        else:
            notify_svc.notify_admins(
                title="Low Fuel Alert",
                message=f"{truck_id} is low on fuel ({fuel_liters:.1f}L remaining). Threshold is {threshold}L.",
                link=f"/fuel/"
            )
            
        _last_alert_sent[truck_id] = now
        log.warning("Low fuel alert sent for %s: %.1fL", truck_id, fuel_liters)