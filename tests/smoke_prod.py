"""
smoke_prod.py — post-deploy smoke test against the live service.

Run from the project root:

    # Windows PowerShell
    $env:SMOKE_EMAIL    = "a-real-test-account@example.com"
    $env:SMOKE_PASSWORD = "the-real-password"
    python smoke_prod.py

    # Windows cmd
    set SMOKE_EMAIL=a-real-test-account@example.com
    set SMOKE_PASSWORD=the-real-password
    python smoke_prod.py

Env vars:
  SMOKE_BASE_URL  — default https://reports.billiearts.com
  SMOKE_EMAIL     — test@gmail.com
  SMOKE_PASSWORD  — 12345678

Exit code 0 = all checks passed, 1 = at least one failed.
Requires: requests.
"""
from __future__ import annotations

import os
import sys

import requests


BASE_URL = os.environ.get("SMOKE_BASE_URL",
                          "https://reports.billiearts.com").rstrip("/")
TIMEOUT = 15


def _get(session, path, expect_status=(200,)):
    url = BASE_URL + path
    r = session.get(url, timeout=TIMEOUT, allow_redirects=False)
    ok = r.status_code in expect_status
    print(f"  {'OK ' if ok else 'FAIL'} GET {path} → {r.status_code}")
    return ok, r


def _post(session, path, data, expect_status=(301, 302)):
    url = BASE_URL + path
    r = session.post(url, data=data, timeout=TIMEOUT, allow_redirects=False)
    ok = r.status_code in expect_status
    print(f"  {'OK ' if ok else 'FAIL'} POST {path} → {r.status_code}")
    return ok, r


def _short_body(r) -> str:
    try:
        text = r.get_data(as_text=True) if hasattr(r, "get_data") else r.text
    except Exception:
        return "<body unreadable>"
    text = " ".join(text.split())
    return text[:300]


def main():
    session = requests.Session()
    session.headers.update({"Origin":  BASE_URL,
                            "Referer": BASE_URL + "/login"})
    ok_all = True

    print("Unauthenticated checks:")
    ok, r = _get(session, "/healthz")
    ok_all &= ok
    if ok:
        try:
            j = r.json()
            ok2 = j.get("status") == "ok"
            print(f"    healthz status = {j.get('status')!r}")
            ok_all &= ok2
        except Exception as exc:
            print(f"    healthz body not JSON: {exc}")
            ok_all = False

    ok, _ = _get(session, "/login")
    ok_all &= ok

    ok, _ = _get(session, "/dashboard", expect_status=(301, 302))
    ok_all &= ok

    email    = os.environ.get("SMOKE_EMAIL")
    password = os.environ.get("SMOKE_PASSWORD")
    if not email or not password:
        print("\nSMOKE_EMAIL / SMOKE_PASSWORD not set — skipping login-only checks.")
        sys.exit(0 if ok_all else 1)

    print("\nLogin:")
    # A successful login is a 302 (to /dashboard for a dashboard-holder,
    # to / for everyone else, or to the `next=` URL). 200 means the
    # login page re-rendered — credentials wrong or CSRF rejected.
    ok, r = _post(session, "/login", {"email": email, "password": password})
    ok_all &= ok
    loc = r.headers.get("Location", "")
    print(f"    Location: {loc}")
    if not ok:
        print(f"    body: {_short_body(r)}")
        print("    ↳ login failed — check SMOKE_EMAIL / SMOKE_PASSWORD; "
              "confirm the account logs in via the browser.")
        sys.exit(1)

    # Sanity: the session cookie must now be set.
    if not session.cookies.get("session"):
        print("    WARN: no session cookie in the jar after login — "
              "the session may have been dropped.")
        ok_all = False

    print("\nAuthenticated checks:")
    for path in ("/reports", "/incidents/", "/drivers/", "/dashboard"):
        ok, r = _get(session, path, expect_status=(200, 403))
        ok_all &= ok
        if r.status_code == 302:
            print(f"    ↳ redirect to {r.headers.get('Location', '?')} "
                  f"— the session cookie did not authenticate")

    ok, r = _get(session, "/api/dashboard", expect_status=(200, 403))
    ok_all &= ok
    if ok and r.status_code == 200:
        try:
            j = r.json()
            for key in ("drivers", "incidents_today", "trucks_on_trip"):
                present = key in j
                print(f"    /api/dashboard key {key}: "
                      f"{'OK' if present else 'MISSING'}")
                ok_all &= present
        except Exception as exc:
            print(f"    /api/dashboard body not JSON: {exc}")
            ok_all = False

    print(f"\n{'ALL CHECKS PASSED' if ok_all else 'SOME CHECKS FAILED'}")
    sys.exit(0 if ok_all else 1)


if __name__ == "__main__":
    main()