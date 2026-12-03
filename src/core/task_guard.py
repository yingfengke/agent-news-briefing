"""task_guard.py - 任务归属日判定与重复执行拦截。

问题背景：
  定时任务 cron 为 UTC 22:30（BJT 次日 06:30），GitHub 调度延迟可达十几小时，
  任务归属日与实际执行日会错位（如 12-02 的任务在 12-03 凌晨才跑完）。
  旧逻辑用 HTML 里的 today-date（执行日）判断是否同日重跑，导致：
    1. 昨天任务今天凌晨跑完后，今天手动跑被误判为重跑，复用旧缓存再调一次 AI；
    2. 今天任务明天凌晨跑完后，明天的定时任务被误判为重跑，同样重复调 AI。

新机制以「任务归属日」为唯一幂等键，台账记录每个归属日是否已成功调用过 AI。
同一归属日再次触发（手动或自动）一律拦截，避免重复计费与重复推送。

归属日推算：
  schedule：以 cron 计划时刻为准。UTC 22:30 对应 BJT 次日 06:30，
    执行时刻 UTC >= 22:30 视为当天 cron，归属日 = UTC 日期 +1；
    执行时刻 UTC < 22:30 视为前一天 cron 延迟执行，归属日 = UTC 日期（BJT 当天）。
  workflow_dispatch / 本地：归属日 = 触发时的 BJT 日期。
  显式 TASK_DATE 环境变量或 workflow input 优先。

显式强制重跑：
  BRIEFING_FORCE=1（或 workflow_dispatch 的 force=true）忽略台账，完整重跑。
"""
import json
import os
from datetime import datetime, timedelta, timezone

from src import config
from src.core.logger import get_logger

log = get_logger("core.task_guard")

# 台账保留天数，与历史标题库保持一致
_KEEP_DAYS = 14
_CRON_HOUR = 22
_CRON_MINUTE = 30
_FORCE_VALUES = ("1", "true", "yes")


def resolve_task_date(trigger: str = "", now_utc: datetime | None = None,
                      explicit: str = "") -> str:
    """返回任务归属日 YYYY-MM-DD（BJT 自然日）。

    trigger 取 github.event_name：schedule / workflow_dispatch / 空（本地）。
    """
    if explicit:
        return explicit
    env_explicit = os.getenv("TASK_DATE", "").strip()
    if env_explicit:
        return env_explicit

    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    trigger = (trigger or os.getenv("TRIGGER_SOURCE", "")).strip()

    if trigger == "schedule":
        # cron 22:30 UTC。>=22:30 属当天 cron（归属次日）；<22:30 属前一天 cron 延迟执行
        if (now.hour, now.minute) >= (_CRON_HOUR, _CRON_MINUTE):
            return (now.date() + timedelta(days=1)).isoformat()
        return now.date().isoformat()

    return config.now_bjt().date().isoformat()


def _load_ledger() -> list[dict]:
    path = config.RUN_LEDGER_FILE
    try:
        if not os.path.exists(path):
            return []
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        runs = data.get("runs")
        return [r for r in runs if isinstance(r, dict)] if isinstance(runs, list) else []
    except Exception as e:
        log.warning("读取运行台账失败: %s", e)
        return []


def _write_ledger(runs: list[dict]) -> bool:
    try:
        os.makedirs(os.path.dirname(config.RUN_LEDGER_FILE), exist_ok=True)
        with open(config.RUN_LEDGER_FILE, "w", encoding="utf-8") as f:
            json.dump({"runs": runs}, f, ensure_ascii=False, indent=1)
        return True
    except Exception as e:
        log.warning("写入运行台账失败: %s", e)
        return False


def already_done(task_date: str) -> bool:
    """该归属日是否已成功调用过 AI。台账不可读时放行（避免误拦首发）。"""
    for run in _load_ledger():
        if str(run.get("task_date", "")) == task_date and run.get("ai") is True:
            return True
    return False


def mark_done(task_date: str, trigger: str = "", ai: bool = True) -> bool:
    """记录该归属日已执行；同归属日覆盖旧记录。"""
    runs = [r for r in _load_ledger() if str(r.get("task_date", "")) != task_date]
    runs.append({
        "task_date": task_date,
        "ran_at": config.now_bjt().isoformat(timespec="seconds"),
        "trigger": trigger or os.getenv("TRIGGER_SOURCE", "") or "local",
        "ai": ai,
    })
    runs.sort(key=lambda r: str(r.get("task_date", "")))
    try:
        cutoff = (config.now_bjt().date() - timedelta(days=_KEEP_DAYS)).isoformat()
        runs = [r for r in runs if str(r.get("task_date", "")) >= cutoff]
    except Exception:
        pass
    return _write_ledger(runs)


def _write_skip_marker(task_date: str) -> None:
    """写拦截标记，供 workflow 跳过发邮件/提交步骤（文件被 *.json 规则忽略）。"""
    try:
        os.makedirs(os.path.dirname(config.SKIP_MARKER_FILE), exist_ok=True)
        with open(config.SKIP_MARKER_FILE, "w", encoding="utf-8") as f:
            json.dump({"task_date": task_date, "skipped": True}, f)
    except Exception as e:
        log.warning("写入拦截标记失败: %s", e)


def clear_skip_marker() -> None:
    try:
        if os.path.exists(config.SKIP_MARKER_FILE):
            os.remove(config.SKIP_MARKER_FILE)
    except Exception as e:
        log.warning("清除拦截标记失败: %s", e)


def evaluate(trigger: str = "", explicit: str = "") -> tuple[str, bool, str]:
    """返回 (归属日, 是否跳过, 原因)。强制重跑时返回 (归属日, False, 'force')。"""
    task_date = resolve_task_date(trigger, explicit=explicit)
    force = os.getenv("BRIEFING_FORCE", "").strip().lower() in _FORCE_VALUES
    # 每次执行先清上次遗留标记，避免缓存复用导致误跳过
    clear_skip_marker()
    if force:
        log.info("任务归属日 %s | 强制重跑（BRIEFING_FORCE）", task_date)
        return task_date, False, "force"
    if already_done(task_date):
        log.warning("任务归属日 %s 已成功执行过，跳过以避免重复调用 AI 与重复推送", task_date)
        _write_skip_marker(task_date)
        return task_date, True, "duplicate"
    log.info("任务归属日 %s | 首次执行", task_date)
    return task_date, False, "fresh"
