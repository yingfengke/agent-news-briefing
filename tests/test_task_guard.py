"""task_guard 单测：归属日推算 + 同归属日重复触发拦截。

覆盖三个关键场景：
  1. 昨天的任务今天凌晨执行（schedule 延迟）归属日仍是昨天；
  2. 今天的任务明天凌晨执行后，明天的定时任务不会被误判为重跑；
  3. 手动触发与自动触发的归属日推算，以及 force 强制重跑。
"""
import json
from datetime import datetime, timezone

import pytest

from src import config
from src.core import task_guard
from src.core.task_guard import (
    resolve_task_date, already_done, mark_done, evaluate, clear_skip_marker,
)


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "RUN_LEDGER_FILE", str(tmp_path / ".briefing_runs.json"))
    monkeypatch.setattr(config, "SKIP_MARKER_FILE", str(tmp_path / ".briefing_skipped.json"))
    monkeypatch.delenv("TASK_DATE", raising=False)
    monkeypatch.delenv("BRIEFING_FORCE", raising=False)
    monkeypatch.delenv("TRIGGER_SOURCE", raising=False)
    yield
    clear_skip_marker()


def _utc(d, h, m):
    return datetime(int(d[:4]), int(d[5:7]), int(d[8:10]), h, m, tzinfo=timezone.utc)


def test_schedule_ontime_attribution_next_bjt_day():
    # UTC 12-02 22:30 -> BJT 12-03 06:30，归属日 12-03
    assert resolve_task_date("schedule", _utc("2026-12-02", 22, 30)) == "2026-12-03"


def test_schedule_delayed_to_next_day_attribution_unchanged():
    # 昨天(12-02)的任务延迟到今天凌晨 UTC 12-02 17:44（BJT 12-03 01:44）执行
    # 归属日仍应是 12-02，而不是执行日 12-03
    assert resolve_task_date("schedule", _utc("2026-12-02", 17, 44)) == "2026-12-02"


def test_schedule_severe_delay_across_utc_midnight():
    # 12-01 22:30 的 cron 延迟到 UTC 12-02 11:06：归属日 12-02
    assert resolve_task_date("schedule", _utc("2026-12-02", 11, 6)) == "2026-12-02"


def test_bjt_0630_boundary():
    """BJT 06:30 业务边界（等价 UTC 22:30）：之前的算前一日，之后算当日。"""
    # BJT 12-04 06:29 = UTC 12-03 22:29 → 属 12-03 的定时延迟执行
    assert resolve_task_date("schedule", _utc("2026-12-03", 22, 29)) == "2026-12-03"
    # BJT 12-04 06:30 = UTC 12-03 22:30 → 已跨边界，算 12-04
    assert resolve_task_date("schedule", _utc("2026-12-03", 22, 30)) == "2026-12-04"
    # BJT 12-04 07:00 = UTC 12-03 23:00 → 算 12-04
    assert resolve_task_date("schedule", _utc("2026-12-03", 23, 0)) == "2026-12-04"


def test_cross_boundary_scheduled_not_blocked_by_manual():
    """手动跑 12-03 后，跨过 12-04 06:30 的定时任务归属 12-04，应放行。"""
    mark_done("2026-12-03", "workflow_dispatch", ai=True)
    _, skip, reason = evaluate("schedule", explicit="2026-12-04")
    assert skip is False and reason == "fresh"
    # 未跨边界的 12-03 归属任务仍被拦截
    _, skip, reason = evaluate("schedule", explicit="2026-12-03")
    assert skip is True and reason == "duplicate"


def test_dispatch_uses_bjt_today(monkeypatch):
    # 手动触发归属日取 BJT 当天；显式 TASK_DATE 优先
    class _FakeDate:
        @staticmethod
        def isoformat():
            return "2026-12-03"
    monkeypatch.setattr(config, "now_bjt", lambda: type("D", (), {"date": staticmethod(_FakeDate)})())
    assert resolve_task_date("workflow_dispatch", _utc("2026-12-03", 13, 0)) == "2026-12-03"
    monkeypatch.setenv("TASK_DATE", "2026-11-30")
    assert resolve_task_date("workflow_dispatch", _utc("2026-12-03", 13, 0)) == "2026-11-30"


def test_same_task_date_blocked_regardless_of_trigger():
    mark_done("2026-12-02", "schedule", ai=True)
    # 任务归属日 12-02 已跑过：无论手动还是自动再次触发都应拦截
    assert already_done("2026-12-02") is True
    date, skip, reason = evaluate("workflow_dispatch", explicit="2026-12-02")
    assert (date, skip, reason) == ("2026-12-02", True, "duplicate")
    date, skip, reason = evaluate("schedule", explicit="2026-12-02")
    assert skip is True
    assert json.loads(open(config.SKIP_MARKER_FILE, encoding="utf-8").read())["skipped"] is True


def test_next_task_date_not_blocked():
    mark_done("2026-12-02", "schedule", ai=True)
    # 12-03 是新归属日，必须放行（即使 12-02 的任务在 12-03 凌晨才跑完）
    _, skip, reason = evaluate("workflow_dispatch", explicit="2026-12-03")
    assert skip is False and reason == "fresh"
    _, skip, reason = evaluate("schedule", explicit="2026-12-03")
    assert skip is False and reason == "fresh"


def test_failed_ai_not_counted_as_done():
    mark_done("2026-12-03", "schedule", ai=False)
    assert already_done("2026-12-03") is False
    _, skip, _ = evaluate("schedule", explicit="2026-12-03")
    assert skip is False


def test_force_bypasses_ledger():
    mark_done("2026-12-03", "schedule", ai=True)
    import os
    os.environ["BRIEFING_FORCE"] = "true"
    try:
        _, skip, reason = evaluate("workflow_dispatch", explicit="2026-12-03")
        assert skip is False and reason == "force"
    finally:
        os.environ.pop("BRIEFING_FORCE", None)


def test_evaluate_clears_stale_marker(monkeypatch):
    import os
    with open(config.SKIP_MARKER_FILE, "w", encoding="utf-8") as f:
        f.write('{"skipped": true}')
    os.environ["BRIEFING_FORCE"] = "1"
    try:
        evaluate("workflow_dispatch", explicit="2026-12-04")
        assert not os.path.exists(config.SKIP_MARKER_FILE)
    finally:
        os.environ.pop("BRIEFING_FORCE", None)
