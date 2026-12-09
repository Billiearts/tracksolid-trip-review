"""
blueprints/fuel.py — Fuel level dashboard, thresholds, and notifications.
"""
from __future__ import annotations
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from flask import (
    Blueprint, render_template, request, redirect, url_for, flash, jsonify, session, abort
)
from decorators import login_required
from services import fuel as fuel_svc
from services import devices as devices_svc
from services.supabase_client import admin_client

log = logging.getLogger(__name__)
bp = Blueprint("fuel", __name__, url_prefix="/fuel")

def _can_view() -> bool:
    if session.get("role") in ("admin", "super_admin"):
        return True
    return "fuel_view" in (session.get("extra_roles") or [])

def _is_admin() -> bool:
    return session.get("role") in ("admin", "super_admin")

@bp.route("/")
@login_required
def index():
    if not _can_view():
        abort(403)

    settings = fuel_svc.get_fuel_settings()
    
    users = []
    if _is_admin():
        try:
            resp = admin_client().table("profiles").select("id, full_name, email").execute()
            users = resp.data or []
        except Exception:
            log.exception("Failed to load users for fuel notification settings")

    devices = devices_svc.get_devices_cached_only() or []
    trucks = []
    for d in devices:
        name = (d.get("deviceName") or "").strip()
        imei = (d.get("imei") or "").strip()
        if not name or not imei:
            continue
        try:
            cat = devices_svc.classify_device(name)
        except Exception:
            cat = "regular"
        if cat != "regular":
            continue
            
        t_setting = settings["truck_settings"].get(name, {})
        trucks.append({
            "truck_id": name,
            "imei": imei,
            "low_threshold": t_setting.get("low") if t_setting.get("low") is not None else settings["global_low"],
            "critical_threshold": t_setting.get("critical") if t_setting.get("critical") is not None else settings["global_critical"],
            "notify_user_ids": t_setting.get("notify_user_ids") or settings["global_notify_ids"],
            "has_override": bool(t_setting)
        })
        
    trucks.sort(key=lambda x: x["truck_id"].lower())

    return render_template(
        "fuel/index.html",
        trucks=trucks,
        global_low=settings["global_low"],
        global_critical=settings["global_critical"],
        global_notify_ids=settings["global_notify_ids"],
        users=users,
        can_edit=_is_admin(),
    )

@bp.route("/api/levels")
@login_required
def api_levels():
    """Fast load - just reads from DB. No API calls."""
    if not _can_view():
        return jsonify({"error": "Unauthorized"}), 403

    stored_levels = fuel_svc.get_stored_fuel_levels()
    
    results = []
    for imei, data in stored_levels.items():
        results.append({
            "truck_id": data["truck_id"],
            "imei": imei,
            "fuel_liters": data["fuel_liters"],
            "last_updated": data["last_updated"]
        })
        
    return jsonify({"levels": results})

@bp.route("/api/refresh", methods=["POST"])
@login_required
def api_refresh():
    """Heavy load - fetches all fuel levels from Tracksolid and saves to DB."""
    if not _can_view():
        return jsonify({"error": "Unauthorized"}), 403

    devices = devices_svc.get_devices_cached_only() or []
    
    trucks_to_fetch = []
    for d in devices:
        name = (d.get("deviceName") or "").strip()
        imei = (d.get("imei") or "").strip()
        if not name or not imei:
            continue
        try:
            cat = devices_svc.classify_device(name)
        except Exception:
            cat = "regular"
        if cat == "regular":
            trucks_to_fetch.append({"name": name, "imei": imei})
    
    def _fetch_and_save(truck):
        level = fuel_svc.get_live_fuel_level(truck["imei"])
        if level is not None:
            fuel_svc.save_fuel_state(truck["imei"], truck["name"], level)
        return {
            "truck_id": truck["name"],
            "imei": truck["imei"],
            "fuel_liters": level if level is not None else -1
        }

    results = []
    with ThreadPoolExecutor(max_workers=10) as pool:
        futures = {pool.submit(_fetch_and_save, t): t for t in trucks_to_fetch}
        for future in as_completed(futures):
            try:
                results.append(future.result())
            except Exception as exc:
                log.error("Failed to fetch fuel in thread: %s", exc)
        
    return jsonify({"levels": results})

@bp.route("/settings", methods=["POST"])
@login_required
def settings():
    if not _is_admin():
        abort(403)

    try:
        global_low = float(request.form.get("global_low", "50.0"))
        global_critical = float(request.form.get("global_critical", "20.0"))
    except ValueError:
        flash("Thresholds must be valid numbers.", "error")
        return redirect(url_for("fuel.index"))

    global_notify = request.form.getlist("global_notify_user_ids")

    overrides = {}
    for key, value in request.form.items():
        if key.startswith("truck_low_"):
            truck_id = key.replace("truck_low_", "")
            critical_key = f"truck_critical_{truck_id}"
            notify_key = f"truck_notify_{truck_id}"
            
            try:
                low_val = float(value) if value else None
                crit_val = float(request.form.get(critical_key)) if request.form.get(critical_key) else None
                notify_ids = request.form.getlist(notify_key)
                
                if low_val is not None or crit_val is not None or notify_ids:
                    overrides[truck_id] = {
                        "low": low_val,
                        "critical": crit_val,
                        "notify_user_ids": notify_ids
                    }
            except ValueError:
                continue

    try:
        fuel_svc.save_fuel_settings(global_low, global_critical, global_notify, overrides)
        flash("Fuel settings updated successfully.", "success")
    except Exception as exc:
        log.exception("Failed to save fuel settings")
        flash(f"Failed to save settings: {exc}", "error")

    return redirect(url_for("fuel.index"))