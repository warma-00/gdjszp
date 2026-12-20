# -*- coding: utf-8 -*-
"""定时调度：每 2 小时一轮增量采集，采集完顺带解析新附件。

为什么是 2 小时而不是 15 分钟：
  教师招聘公告是以「天」为单位的，2 小时延迟完全够用；
  高频轮询只会给政务站添压力、提高被封 IP 的概率。

也可以单独跑（不依赖 web 服务）：
    uv run python -m app.schedule
"""
from __future__ import annotations

import datetime
import traceback
from typing import Any, Dict, List

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from . import attach_run, collector, db

INTERVAL_HOURS = 12
SCHEDULE_HOURS = "9,21"   # 保留常量，下面调度改为隔天一次
SCHEDULE_DAY = "*/2"       # 每隔一天
SCHEDULE_AT_HOUR = "9"     # 上午 9 点

_scheduler: BackgroundScheduler | None = None


def run_round() -> Dict[str, Any]:
    """跑一轮：采集 → 解析新附件。"""
    started = datetime.datetime.now()
    result: Dict[str, Any] = {"started": started.isoformat(timespec="seconds")}
    try:
        db.init_db()
        sources = [s for s in collector.load_sources() if s.get("enabled", True)]
        new_total = 0
        errs: List[str] = []
        with collector.make_client() as client:
            for src in sources:
                try:
                    res = collector.collect_source(client, src)
                    new_total += res.get("new", 0)
                    if res.get("error"):
                        errs.append("%s: %s" % (src["id"], res["error"]))
                except Exception as e:  # noqa: BLE001
                    errs.append("%s: %s" % (src["id"], e))

        result["new_announcements"] = new_total
        result["collect_errors"] = errs

        # 解析新附件（只处理未解析的）
        try:
            attach_run.main([])
            result["attachments"] = "ok"
        except Exception as e:  # noqa: BLE001
            result["attachments"] = "failed: %s" % e

        # 补生成转载源岗位：标题里写清了学科的招聘，生成岗位行（标低置信度）
        try:
            import re as _re

            from . import subject as _subj

            with db.connect() as conn:
                _rows = conn.execute(
                    """SELECT a.id, a.title FROM announcement a
                       WHERE a.source_id IN ('offcn_jszp','huatu_jsks') AND a.relevant=1
                         AND a.doc_type='招聘公告'
                         AND NOT EXISTS (SELECT 1 FROM position p WHERE p.announcement_id=a.id)"""
                ).fetchall()
                _n = 0
                for _a in _rows:
                    _t = _a["title"] or ""
                    if not _re.search(r"教师|老师|教员|任教", _t):
                        continue
                    _subs = _subj.detect_subjects(_t)
                    if not _subs:
                        continue
                    _stage = _subj.detect_stage(_t)
                    _m = _re.search(r"(\d+)\s*人", _t)
                    _hc = int(_m.group(1)) if _m else None
                    for _s in _subs:
                        conn.execute(
                            """INSERT INTO position (announcement_id, subject, stage, school,
                                headcount, education, major, age, cert, note, confidence)
                               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                            (_a["id"], _s, _stage, "",
                             _hc if len(_subs) == 1 else None,
                             "", "", "", "",
                             "转载信息，人数与要求请核对官方原文", 0.4),
                        )
                        _n += 1
                conn.commit()
                result["aggregator_backfill"] = _n
        except Exception as e:  # noqa: BLE001
            result["aggregator_backfill"] = "failed: %s" % e

        # 有岗位新出现就推微信（config/notify.yaml 里 enabled=true 才真发）
        try:
            from . import notify as _notify

            result["notify"] = _notify.notify_new_positions()
        except Exception as e:  # noqa: BLE001
            result["notify"] = {"sent": False, "error": "%s: %s" % (type(e).__name__, e)}

        result["ok"] = True
    except Exception as e:  # noqa: BLE001
        result["ok"] = False
        result["error"] = "%s: %s" % (type(e).__name__, e)
        result["trace"] = traceback.format_exc()[-800:]

    result["finished"] = datetime.datetime.now().isoformat(timespec="seconds")
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO crawl_log (source_id, started_at, finished_at, new_count, err_count, message)"
            " VALUES (?,?,?,?,?,?)",
            (
                "__round__",
                result["started"],
                result["finished"],
                result.get("new_announcements", 0),
                len(result.get("collect_errors") or []),
                result.get("error", ""),
            ),
        )
        conn.commit()
    return result


def start() -> BackgroundScheduler:
    """启动后台调度：每隔一天上午 9:07 跑一轮。"""
    global _scheduler
    if _scheduler is not None:
        return _scheduler

    sch = BackgroundScheduler(timezone="Asia/Shanghai")
    sch.add_job(
        run_round,
        CronTrigger(day=SCHEDULE_DAY, hour=SCHEDULE_AT_HOUR, minute=7),
        id="collect_round",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=7200,
    )
    sch.start()
    _scheduler = sch
    return sch


def shutdown() -> None:
    global _scheduler
    if _scheduler is not None:
        try:
            _scheduler.shutdown(wait=False)
        except Exception:
            pass
        _scheduler = None


def main() -> int:
    print("启动定时采集：每隔一天上午 %s:07 跑一轮，Ctrl+C 退出" % SCHEDULE_AT_HOUR)
    start()
    print("立即跑一轮…")
    res = run_round()
    print("本轮结果：新增 %s 条公告，错误 %s 个"
          % (res.get("new_announcements"), len(res.get("collect_errors") or [])))
    try:
        import time

        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        print("\n退出")
        shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
