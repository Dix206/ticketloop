"""No test may reach the real server: the metrics files default to /opt/ticketloop/metrics.

An unpatched `housekeeping.run` once overwrote the live `housekeeping.prom` there (with a made-up
clock), which blanked two dashboard tiles. Every test gets its own root without a metrics directory;
tests that exercise the files patch `TICKETLOOP_ROOT` themselves.
"""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _own_ticketloop_root(tmp_path, monkeypatch):
    monkeypatch.setenv("TICKETLOOP_ROOT", str(tmp_path))
