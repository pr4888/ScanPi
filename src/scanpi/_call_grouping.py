"""Conversation grouping for the dashboard call list — research item #6.

Trunk-recorder / OpenMHz collapse consecutive back-to-back calls on the
same talkgroup within a short window into ONE expandable "conversation"
row. This module provides the Python implementation that the dashboard
JS mirrors in the browser; it's also the contract that any other code
(MQTT-side, export, etc.) can lean on.

Group rule (per the agent contract):

  Two or more *consecutive* calls with the same ``(tool, tg_name)``
  pair (no other TG between them) whose ``start_ts`` are within
  ``window_s`` seconds become one conversation row. Default window is
  30 s — same as trunk-recorder's "conversation" timeout.

Output shape for each group:

    {
        "kind":         "conversation" if len(calls) > 1 else "single",
        "count":        len(calls),
        "tool":         calls[0]["tool"],
        "tg_name":      calls[0]["tg_name"],
        "start_ts":     calls[0]["start_ts"],        # first
        "end_ts":       calls[-1]["start_ts"],       # last (anchor only)
        "duration_s":   sum of every member's duration_s (None contributes 0),
        "transcript":   " … ".join of non-empty member transcripts,
        "calls":        the original list of input dicts, in order received,
    }

The function is pure: no I/O, no logging, no clock reads — easy to unit
test, easy to call from `renderRecent()` in app_v3.py via a transpiled
shadow implementation in the browser.
"""
from __future__ import annotations

from typing import Any


def group_calls(items: list[dict[str, Any]], window_s: float = 30.0) -> list[dict[str, Any]]:
    """Collapse runs of back-to-back same-TG calls into conversation rows.

    Args:
        items: An ordered list of call dicts. Each must have keys ``tool``,
            ``tg_name``, ``start_ts``; ``duration_s`` and ``transcript``
            are looked up if present.  The list is treated as the *display*
            order — typically newest-first as the dashboard hands it over.
        window_s: Maximum gap between two consecutive calls (by their
            ``start_ts`` values) that still counts as the same
            conversation. Default 30 s matches trunk-recorder's
            conversation timeout.

    Returns:
        A new list of group dicts (see module docstring for the shape).
        Single-call groups are still emitted with ``kind == "single"`` and
        ``count == 1`` so callers can render every output uniformly.

    The function is direction-agnostic — it accepts the input in whatever
    order the caller hands it over and only compares **adjacent** items.
    For the dashboard the caller hands newest-first, so the "gap" between
    two adjacent items is ``abs(a.start_ts - b.start_ts)``.
    """
    if not items:
        return []

    groups: list[dict[str, Any]] = []
    current: list[dict[str, Any]] = [items[0]]

    for prev, item in zip(items, items[1:]):
        same_tool = item.get("tool") == prev.get("tool")
        same_tg = item.get("tg_name") == prev.get("tg_name")
        # ``abs`` keeps us order-agnostic; both items are adjacent in the
        # caller's display list, so the gap is the distance between their
        # timestamps regardless of which way time flows in the list.
        try:
            gap = abs(float(item.get("start_ts", 0)) - float(prev.get("start_ts", 0)))
        except (TypeError, ValueError):
            gap = float("inf")
        within_window = gap <= window_s
        if same_tool and same_tg and within_window:
            current.append(item)
        else:
            groups.append(_finalize(current))
            current = [item]

    groups.append(_finalize(current))
    return groups


def _finalize(calls: list[dict[str, Any]]) -> dict[str, Any]:
    """Collapse one run of calls into the group output dict."""
    first = calls[0]
    last = calls[-1]
    total_duration = 0.0
    saw_any_duration = False
    for c in calls:
        d = c.get("duration_s")
        if d is None:
            continue
        try:
            total_duration += float(d)
            saw_any_duration = True
        except (TypeError, ValueError):
            continue
    parts = [str(c.get("transcript", "")).strip() for c in calls]
    parts = [p for p in parts if p]
    return {
        "kind": "conversation" if len(calls) > 1 else "single",
        "count": len(calls),
        "tool": first.get("tool"),
        "tg_name": first.get("tg_name"),
        "start_ts": first.get("start_ts"),
        "end_ts": last.get("start_ts"),
        "duration_s": total_duration if saw_any_duration else None,
        "transcript": " … ".join(parts),
        "calls": list(calls),
    }
