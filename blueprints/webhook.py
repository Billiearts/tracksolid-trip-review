"""
blueprints/webhook.py — Tracksolid Pro webhook receiver.
"""
from __future__ import annotations
import logging
import os
import threading
import json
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
        log.info("webhook: GET probe acknowledged")
        return jsonify({"code": 0, "message": "success"}), 200

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        log.warning("webhook: non-dict payload received")
        return jsonify({"code": 0, "message": "success"}), 200

    # Log the ENTIRE payload so we can see what Tracksolid actually sends
    log.info("webhook PAYLOAD: %s", json.dumps(payload, indent=2, default=str))

    msg_type = (payload.get("msgType") or "").strip()
    log.info("webhook: msgType=%r", msg_type)

    if msg_type == "jimi.push.device.alarm":
        # Try multiple IMEI locations
        imei = None
        data = payload.get("data") or {}
        result = payload.get("result") or {}
        
        # Common IMEI locations in Tracksolid webhooks
        for source in (data, result, payload):
            if isinstance(source, dict):
                imei = source.get("imei")
                if imei:
                    break

        log.info("webhook: extracted imei=%r", imei)

        if imei:
            try:
                dev = devices_svc.find_device(imei)
                if dev:
                    truck_name = dev.get("deviceName")
                    if truck_name:
                        log.info("webhook: triggering fuel check for %s (%s)", truck_name, imei)
                        threading.Thread(
                            target=check_single_truck_fuel, 
                            args=(truck_name, imei), 
                            daemon=True
                        ).start()
                    else:
                        log.warning("webhook: device found but no deviceName for %s", imei)
                else:
                    log.warning("webhook: no device found for imei=%s", imei)
            except Exception:
                log.exception("webhook: fuel check trigger failed")
        else:
            log.warning("webhook: could not extract IMEI from payload")

    return jsonify({"code": 0, "message": "success"}), 200