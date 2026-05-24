"""Smoke test — verify app_v3 imports + DASHBOARD_BODY contains the new
engagement / bursts markers added by feat-engagement-anomaly. Acts as the
"served HTML" grep proxy the task asked for.

This isn't a substitute for E2E browser testing (we can't render JS in pytest),
but it confirms the UI surfaces actually show up in the source the server
will hand out — catching the "I forgot to wire it" class of bug.
"""
from __future__ import annotations

import importlib


def _dashboard_body() -> str:
    # fastapi must be installed for app_v3 import (it is — see pyproject).
    mod = importlib.import_module("scanpi.app_v3")
    return mod.DASHBOARD_BODY


def test_dashboard_includes_star_button_machinery():
    body = _dashboard_body()
    # CSS class + JS state + handler — all three must be present or the
    # star UI is half-wired and won't actually toggle.
    assert "star-btn" in body
    assert "_starredKeys" in body
    assert "_toggleStar" in body
    # The localStorage graceful-degradation key per the spec.
    assert "scanpi.engagement.stars" in body
    # Amber glow on starred rows (visual spec).
    assert ".call-row.starred" in body


def test_dashboard_includes_engagement_emit():
    body = _dashboard_body()
    # The actual POST target + helper. If renamed, anything keying on the
    # endpoint will silently 404 in production.
    assert "/v1/engagement" in body
    assert "_engagementSend" in body
    # The 1-second play-threshold instrumentation.
    assert "_PLAYED_THRESHOLD_S" in body
    assert "timeupdate" in body


def test_dashboard_includes_skip_button():
    body = _dashboard_body()
    assert "np-skip-btn" in body
    assert "SKIP" in body


def test_dashboard_includes_bursts_panel():
    """Bursts panel should be visible in served HTML — both the panel
    container and the JS that populates it from /tools/op25/api/bursts.
    """
    body = _dashboard_body()
    # Panel container (header + ids hit by the JS).
    assert "bursts-panel" in body
    assert "Bursts (last hour)" in body
    assert "bursts-list" in body
    # JS hook + polling interval.
    assert "renderBursts" in body
    assert "/tools/op25/api/bursts" in body
