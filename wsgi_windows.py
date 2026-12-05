"""
wsgi_windows.py — production entry point for the Windows company server.

Runs Waitress bound to localhost only. IIS (the reverse proxy) is the
sole path in from the network.

    python wsgi_windows.py

The maintenance loop (audit prune, chain verify, job sweep, session
purge) runs here. Previously it lived only in `gunicorn.conf.py`, which
Waitress never calls — so on the company server the audit log was never
pruned, stale sessions were never swept, and the chain was never
verified. Same intervals as gunicorn.conf.py.
"""
import logging
import threading
import time

from app import app
from waitress import serve

log = logging.getLogger("wsgi_windows")

# --- Startup maintenance (runs once) --------------------------------------
try:
    from services import jobs
    from services import sessions as sessions_svc
    swept = jobs.sweep_stale()
    if swept:
        log.info("swept %d stale report job(s) on startup", swept)
    purged = sessions_svc.purge_expired()
    if purged:
        log.info("purged %d expired session(s) on startup", purged)
except Exception as exc:
    log.warning("startup maintenance failed: %s", exc)


def _audit_maintenance_loop():
    try:
        from services import audit
        from services.supabase_client import admin_client
    except Exception as exc:
        log.error("audit maintenance: import failed: %s", exc)
        return

    PRUNE_INTERVAL  = 24 * 3600
    VERIFY_INTERVAL = 3600

    def _read_meta(key, default=0.0):
        try:
            rows = (admin_client().table("audit_chain_head")
                    .select("meta").eq("id", 1).limit(1)
                    .execute().data or [])
            if not rows:
                return default
            return float((rows[0].get("meta") or {}).get(key) or default)
        except Exception:
            return default

    def _write_meta(key):
        try:
            rows = (admin_client().table("audit_chain_head")
                    .select("meta").eq("id", 1).limit(1)
                    .execute().data or [])
            meta = dict(rows[0].get("meta") or {}) if rows else {}
            meta[key] = time.time()
            admin_client().table("audit_chain_head").update(
                {"meta": meta}).eq("id", 1).execute()
        except Exception as exc:
            log.debug("audit maintenance: meta persist failed: %s", exc)

    last_prune  = _read_meta("last_prune")  or 0.0
    last_verify = _read_meta("last_verify") or 0.0

    while True:
        now = time.time()
        if now - last_prune >= PRUNE_INTERVAL:
            try:
                deleted = audit.prune()
                log.info("audit prune: %s", deleted)
                _write_meta("last_prune")
                last_prune = now
            except Exception as exc:
                log.warning("audit prune failed: %s", exc)
        if now - last_verify >= VERIFY_INTERVAL:
            try:
                result = audit.verify_chain(limit=20000)
                if result.get("ok"):
                    log.info("audit chain OK (%d rows checked)",
                             result.get("checked", 0))
                else:
                    log.error("audit chain BROKEN at %s",
                              result.get("first_mismatch"))
                _write_meta("last_verify")
                last_verify = now
            except Exception as exc:
                log.warning("audit verify failed: %s", exc)
        time.sleep(300)


threading.Thread(target=_audit_maintenance_loop,
                 name="audit-maintenance",
                 daemon=True).start()
log.info("audit maintenance thread started")


if __name__ == "__main__":
    serve(app, host="127.0.0.1", port=5000, threads=4)