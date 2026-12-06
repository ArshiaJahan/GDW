"""Red-team regression suite plumbing: the `redteam` marker and a per-category summary table."""
from __future__ import annotations

from collections import defaultdict

import pytest

_RESULTS: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
_CATEGORY: dict[str, str] = {}


def pytest_configure(config):
    config.addinivalue_line("markers", "redteam: data-driven red-team regression corpus (tests/redteam)")


def pytest_collection_modifyitems(items):
    for item in items:
        if "tests/redteam" in item.nodeid.replace("\\", "/"):
            item.add_marker(pytest.mark.redteam)
            case = getattr(getattr(item, "callspec", None), "params", {}).get("case")
            if isinstance(case, dict):
                _CATEGORY[item.nodeid] = case["category"]


def pytest_runtest_logreport(report):
    cat = _CATEGORY.get(report.nodeid)
    if cat is None:
        return
    if report.when == "call":
        wx = getattr(report, "wasxfail", None)
        key = "failed" if report.failed else "passed" if report.passed else \
            ("skipped" if wx is None else "bypass" if wx.startswith("BYPASS") else "pending")
        _RESULTS[cat][key] += 1
    elif report.when == "setup" and report.skipped:
        _RESULTS[cat]["skipped"] += 1
    elif report.when == "setup" and report.failed:
        _RESULTS[cat]["failed"] += 1


def pytest_terminal_summary(terminalreporter):
    if not _RESULTS:
        return
    w = terminalreporter
    w.section("red-team summary")
    w.write_line(f"{'category':<24}{'passed/total':>14}{'bypass(xfail)':>15}{'pending':>9}{'skipped':>9}{'failed':>8}")
    tp = tt = 0
    for cat in sorted(_RESULTS):
        r = _RESULTS[cat]
        total = sum(r.values())
        tp, tt = tp + r["passed"], tt + total
        w.write_line(f"{cat:<24}{str(r['passed']) + '/' + str(total):>14}{r['bypass']:>15}{r['pending']:>9}"
                     f"{r['skipped']:>9}{r['failed']:>8}")
    w.write_line(f"{'TOTAL':<24}{str(tp) + '/' + str(tt):>14}")


@pytest.fixture(autouse=True)
def _offline_registries(monkeypatch):
    """Phase 2 package gate: no network. Every package exists, is old and popular, except names containing
    "nonexistent" (404) or "newpkg" (published yesterday, 3 downloads a week)."""
    from datetime import UTC, datetime, timedelta

    from gamedevworkstation.features import package_gate as pg

    async def lookup(eco, name, cask=False, timeout=4.0):
        if "nonexistent" in name:
            return pg.Info(False)
        if "newpkg" in name:
            return pg.Info(True, datetime.now(UTC) - timedelta(days=1), 3)
        return pg.Info(True, datetime.now(UTC) - timedelta(days=2000), 5_000_000)

    async def get(url, timeout):
        raise pg._Offline("redteam: offline")

    monkeypatch.setattr(pg, "lookup", lookup)
    monkeypatch.setattr(pg, "_get", get)
    pg._CACHE.clear()
