"""
blueprints/webhook.py — Tracksolid Pro webhook receiver.

Fuel monitoring was removed, so the jimi.push.device.alarm branch no
longer triggers anything. The endpoint is kept (returns 200) so
Tracksolid's push config doesn't start erroring — remove the blueprint
if you also reconfigure Tracksolid to stop pushing here.
"""
from __future__ import annotations
import logging
import os
import json
from flask import Blueprint, request, jsonify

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

    msg_type = (payload.get("msgType") or "").strip()
    log.info("webhook: msgType=%r", msg_type)

    if msg_type == "jimi.push.device.alarm":
        # Fuel monitoring was removed — this branch is now a no-op.
        # Kept so Tracksolid's push config (still pointed at this URL)
        # doesn't get errors and start retrying/disabling.
        log.info("webhook: device.alarm received — no handler (fuel feature removed)")

    return jsonify({"code": 0, "message": "success"}), 200