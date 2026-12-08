"""
blueprints/webhook.py — Tracksolid Pro webhook receiver.
"""
from __future__ import annotations
import logging
import os
import threading
from flask import Blueprint, request, jsonify
from services import devices as devices_svc
from services.fuel_worker import check_single_truck_fuel

log = logging.getLogger(__name__)
bp = Blueprint("webhook", __name__, url_prefix="/webhook")
_WEBHOOK_TOKEN = os.environ.get("WEBHOOK_TOKEN", "")

def _token_ok() -> bool:
    if not _WEBHOOK_TOKEN:
        log.error("WEBHOOK_TOKEN is not set — rejecting push")
        return False
    supplied = (request.args.get("token") or "").strip()
    return supplied == _WEBHOOK_TOKEN

@bp.route("/jimi", methods=["GET", "POST"])
def jimi():
    if not _token_ok():
        log.warning("webhook: rejected request (bad or missing token)")
        return jsonify({"status": "forbidden"}), 403

    # GET probe from the portal
    if request.method == "GET":
        return jsonify({"code": 0, "message": "success"}), 200

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"code": 0, "message": "success"}), 200

    msg_type = (payload.get("msgType") or "").strip()

    if msg_type == "jimi.push.device.alarm":
        # Trigger background fuel check if we can extract the IMEI
        try:
            # Tracksolid usually nests data inside a 'data' object or 'result'
            data = payload.get("data") or {}
            imei = data.get("imei")
            if not imei:
                # Fallback if it's nested in result
                result = payload.get("result") or {}
                imei = result.get("imei")
            
            if imei:
                dev = devices_svc.find_device(imei)
                if dev:
                    truck_name = dev.get("deviceName")
                    if truck_name:
                        # Fire and forget thread so we don't block the webhook response
                        threading.Thread(
                            target=check_single_truck_fuel, 
                            args=(truck_name, imei), 
                            daemon=True
                        ).start()
        except Exception:
            log.exception("webhook: fuel check trigger failed")

    return jsonify({"code": 0, "message": "success"}), 200