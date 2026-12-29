"""
conftest.py — shared pytest fixtures.
"""
from __future__ import annotations

import pytest

from app import app


@pytest.fixture
def client():
    """Flask test client bound to the real app."""
    app.config["TESTING"] = True
    with app.test_client() as c:
        yield c


@pytest.fixture(autouse=True)
def _reset_login_rate_limits():
    """Clear the in-process login rate-limit buckets before each test.

    `blueprints.auth._rate_windows` is module-level and persists across
    tests in the same process — so a sequence of POST /login calls in
    test_dashboard_access.py's redirect tests exhausts the per-email
    limit (5 in 15 min) and the later tests get 429.

    Clearing before each test means each test starts from a clean slate.
    """
    try:
        import blueprints.auth as auth_bp
        auth_bp._rate_windows.clear()
    except Exception:
        pass
    yield
    try:
        import blueprints.auth as auth_bp
        auth_bp._rate_windows.clear()
    except Exception:
        pass