# -*- coding: utf-8 -*-
"""FastAPI 应用层：页面路由 + JSON API。

启动：
    uv run uvicorn app.main:app --host 127.0.0.1 --port 8848 --reload
"""
from __future__ import annotations

import datetime
import pathlib
from typing import Any, Dict, List, Optional, Tuple

from fastapi import FastAPI, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from urllib.parse import quote

from . import db, ingest, schedule
from . import subject as subj

ROOT = pathlib.Path(__file__).resolve().parent.parent
TEMPLATES = ROOT / "app" / "templates"
STATIC = ROOT / "app" / "static"

app = FastAPI(title="广东教师招聘信息集成", version="0.1.0")


@app.middleware("http")
async def _no_cache_html(request: Request, call_next):
    """HTML 不缓存，避免浏览器拿着旧页面配新样式导致排版错乱。"""
    response = await call_next(request)
    ctype = response.headers.get("content-type", "")
    if ctype.startswith("text/html"):
        response.headers["Cache-Control"] = "no-store, must-revalidate"
        response.headers["Pragma"] = "no-cache"
    return response
templates = Jinja2Templates(directory=str(TEMPLATES))

if STATIC.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC)), name="static")


# ---------------------------------------------------------------- 工具
def today() -> str:
    return datetime.date.today().isoformat()


def fmt_days(date_str: Optional[str]) -> Optional[int]:
    """距离今天还有几天；已过期返回负数。"""
    if not date_str:
        return None
    try:
        d = datetime.date.fromisoformat(date_str[:10])
    except ValueError:
        return None
    return (d - datetime.date.today()).days


# 只展示 2026 下半年起的信息（用户不要 2026 上半年的旧数据）
MIN_PUBLISHED = "2026-07-01"


def base_ctx(request: Request, active: str = "") -> Dict[str, Any]:
    return {
        "request": request,
        "active": active,
        "today": today(),
        "subjects": subj.SUBJECT_NAMES,
        "stages": subj.STAGE_NAMES,
        "regions": subj.REGIONS,
        "g_pos": db.scalar(
            """SELECT COUNT(*) FROM position p JOIN announcement a ON a.id=p.announcement_id
               WHERE p.subject<>'' AND a.relevant=1 AND COALESCE(a.published_at,'') >= ?""",
            (MIN_PUBLISHED,),
        ),
        "g_ann": db.scalar(
            """SELECT COUNT(*) FROM announcement
               WHERE relevant=1 AND doc_type='招聘公告' AND COALESCE(published_at,'') >= ?""",
            (MIN_PUBLISHED,),
        ),
    }


# ---------------------------------------------------------------- 查询
POSITION_SELECT = """
SELECT * FROM (
  SELECT p.id, p.subject, p.stage, p.school, p.headcount, p.education, p.major, p.age,
         p.cert, p.note, p.confidence,
         COALESCE(NULLIF(p.region,''), a.region) AS region,
         a.id AS ann_id, a.title, a.unit, a.url, a.published_at,
         a.source_id,
         a.doc_type, a.category, a.is_establishment, a.headcount AS ann_headcount,
         (SELECT MIN(e.start_date) FROM exam_event e
           WHERE e.announcement_id=a.id AND e.kind='报名') AS apply_start,
         (SELECT MAX(COALESCE(e.end_date, e.start_date)) FROM exam_event e
           WHERE e.announcement_id=a.id AND e.kind='报名') AS apply_end,
         (SELECT MIN(e.start_date) FROM exam_event e
           WHERE e.announcement_id=a.id AND e.kind='笔试') AS written_date,
         (SELECT e.place FROM exam_event e
           WHERE e.announcement_id=a.id AND e.kind='笔试' AND e.place<>'' LIMIT 1) AS written_place,
         ROW_NUMBER() OVER (
           PARTITION BY a.id, p.subject, p.stage, p.school, COALESCE(p.headcount,-1), COALESCE(p.note,'')
           ORDER BY p.id
         ) AS rn
  FROM position p
  JOIN announcement a ON a.id = p.announcement_id
  {where}
) WHERE rn = 1
"""


APPLY_END_EXPR = (
    "(SELECT MAX(COALESCE(e.end_date, e.start_date)) FROM exam_event e "
    "WHERE e.announcement_id=a.id AND e.kind='报名')"
)


def query_positions(
    subject: str = "",
    region: str = "",
    stage: str = "",
    est: str = "",
    doc_type: str = "招聘公告",
    keyword: str = "",
    status: str = "",
    sort: str = "latest",
    limit: int = 300,
    offset: int = 0,
) -> List[Dict[str, Any]]:
    where, params = build_filters(
        subject=subject, region=region, stage=stage, est=est,
        doc_type=doc_type, keyword=keyword, status=status,
    )
    sql = POSITION_SELECT.format(where="WHERE " + where)
    if sort == "deadline":
        sql += " ORDER BY (" + APPLY_END_EXPR + ") IS NULL, " + APPLY_END_EXPR + " ASC LIMIT ? OFFSET ?"
    else:
        sql += " ORDER BY COALESCE(published_at,'') DESC, subject LIMIT ? OFFSET ?"
    params += [limit, offset]

    rows = db.rows(sql, params)
    for r in rows:
        r["days_left"] = fmt_days(r.get("apply_end"))
    return rows


def build_filters(
    subject: str = "",
    region: str = "",
    stage: str = "",
    est: str = "",
    doc_type: str = "招聘公告",
    keyword: str = "",
    status: str = "",
) -> Tuple[str, List[Any]]:
    where = ["1=1"]
    params: List[Any] = []

    # 只要教师相关的招聘公告（博士后、辅导员、行政教辅已在采集时筛除）
    where.append("a.relevant = 1")
    # 学科为空的岗位不展示（会出现空白学科标签）
    where.append("p.subject <> ''")
    where.append("p.subject IS NOT NULL")
    # 只要 2026 下半年起的信息
    where.append("COALESCE(a.published_at,'') >= ?")
    params.append(MIN_PUBLISHED)

    if subject:
        where.append("p.subject = ?")
        params.append(subject)
    if region:
        where.append("COALESCE(NULLIF(p.region,''), a.region) = ?")
        params.append(region)
    if stage:
        where.append("p.stage = ?")
        params.append(stage)
    if est == "1":
        where.append("a.is_establishment = 1")
    elif est == "0":
        where.append("a.is_establishment = 0")
    if doc_type:
        where.append("a.doc_type = ?")
        params.append(doc_type)
    if status == "open":
        where.append("(" + APPLY_END_EXPR + " IS NULL OR " + APPLY_END_EXPR + " >= ?)")
        params.append(today())
    elif status == "closed":
        where.append("(" + APPLY_END_EXPR + " IS NOT NULL AND " + APPLY_END_EXPR + " < ?)")
        params.append(today())
    if keyword:
        where.append(
            "(a.title LIKE ? OR p.major LIKE ? OR a.unit LIKE ? OR p.school LIKE ? OR p.note LIKE ?)"
        )
        kw = "%" + keyword + "%"
        params += [kw, kw, kw, kw, kw]

    return " AND ".join(where), params


def count_positions(**kw: Any) -> int:
    where, params = build_filters(**kw)
    sql = POSITION_SELECT.format(where="WHERE " + where)
    sql = "SELECT COUNT(*) FROM (" + sql + ")"
    return db.scalar(sql, params)


def sum_positions_people(**kw: Any) -> int:
    """当前筛选条件下的招聘人数合计。"""
    where, params = build_filters(**kw)
    sql = POSITION_SELECT.format(where="WHERE " + where)
    sql = "SELECT COALESCE(SUM(headcount),0) FROM (" + sql + ")"
    return int(db.scalar(sql, params) or 0)


def subject_summary() -> List[Dict[str, Any]]:
    """各学科汇总：岗位数、招聘人数（去重后）。"""
    rows = db.rows(
        POSITION_SELECT.format(
            where="WHERE a.doc_type IN ('招聘公告','线索') AND p.subject<>'' "
                  "AND COALESCE(a.published_at,'') >= ?"
        ),
        (MIN_PUBLISHED,),
    )
    # 拿到的是去重后的明细，直接在 Python 里汇总
    agg: Dict[str, Dict[str, int]] = {}
    for r in rows:
        s = r["subject"]
        d = agg.setdefault(s, {"post_count": 0, "total_people": 0, "ann_ids": 0})
        d["post_count"] += 1
        d["total_people"] += r["headcount"] or 0

    out = []
    for name in subj.SUBJECT_NAMES:
        d = agg.get(name, {"post_count": 0, "total_people": 0})
        out.append(
            {
                "subject": name,
                "post_count": d["post_count"],
                "total_people": d["total_people"],
            }
        )
    return out


# ---------------------------------------------------------------- 页面
@app.get("/", response_class=HTMLResponse)
def page_index(
    request: Request,
    subject: str = "",
    region: str = "",
    stage: str = "",
    est: str = "",
    status: str = "",
    q: str = "",
    page: int = 1,
) -> HTMLResponse:
    """首页 = 岗位速查（只看物理/化学/音乐舞蹈，只含教师岗）。"""
    per_page = 30
    page = max(1, page)
    filters = dict(subject=subject, region=region, stage=stage, est=est,
                   doc_type="招聘公告", keyword=q, status=status)
    total = count_positions(**filters)
    total_people = sum_positions_people(**filters)
    pages = max(1, (total + per_page - 1) // per_page)
    if page > pages:
        page = pages

    rows = query_positions(
        subject=subject, region=region, stage=stage, est=est, doc_type="招聘公告",
        keyword=q, status=status, limit=per_page, offset=(page - 1) * per_page,
    )
    stats = subject_summary()
    total_all = sum(s["total_people"] for s in stats)

    # 官方/转载公告确实在招教师，但未拆出三科明细的，单独列出来供点开原文。
    # 优先展示“还能报名”的（截止日 >= 今天），再按截止日近→远。
    _unclass_where = """
        WHERE a.doc_type='招聘公告' AND a.relevant=1
          AND a.source_id <> 'xiaohongshu'
          AND NOT EXISTS (SELECT 1 FROM position p WHERE p.announcement_id=a.id)
          AND COALESCE(a.published_at,'') >= '2026-07-01'
          AND a.title NOT LIKE '%博士%' AND a.title NOT LIKE '%高层次%'
          AND a.title NOT LIKE '%临聘%' AND a.title NOT LIKE '%合同制%'
          AND a.title NOT LIKE '%工作人员%' AND a.title NOT LIKE '%教辅%'
          AND a.title NOT LIKE '%保育员%' AND a.title NOT LIKE '%后勤%'
    """
    unclassified = db.rows(
        """
        SELECT * FROM (
          SELECT a.id, a.title, a.region, a.headcount, a.published_at, a.source_id, a.url,
                 (SELECT MAX(COALESCE(e.end_date, e.start_date)) FROM exam_event e
                   WHERE e.announcement_id=a.id AND e.kind='报名') AS apply_end
          FROM announcement a
        """ + _unclass_where + """
        ) t
        WHERE t.apply_end IS NULL OR t.apply_end >= date('now')
        ORDER BY (t.apply_end IS NULL), t.apply_end ASC, COALESCE(t.published_at,'') DESC
        LIMIT 10
        """
    )
    unclassified_total = db.scalar(
        "SELECT COUNT(*) FROM (SELECT a.id, (SELECT MAX(COALESCE(e.end_date, e.start_date)) "
        "FROM exam_event e WHERE e.announcement_id=a.id AND e.kind='报名') AS apply_end "
        "FROM announcement a " + _unclass_where + ") t "
        "WHERE t.apply_end IS NULL OR t.apply_end >= date('now')"
    )
    for r in unclassified:
        r["days_left"] = fmt_days(r.get("apply_end"))

    ctx = base_ctx(request, "positions")
    list_url = request.url.path + (("?" + request.url.query) if request.url.query else "")
    ctx.update(
        {
            "rows": rows,
            "subject_stats": stats,
            "total": total,
            "total_people": total_people,
            "total_all": total_all,
            "page": page,
            "pages": pages,
            "unclassified": unclassified,
            "unclassified_total": unclassified_total,
            "list_url": list_url,
            "f": {"subject": subject, "region": region, "stage": stage,
                  "est": est, "status": status, "q": q},
        }
    )
    return templates.TemplateResponse(request, "positions.html", ctx)


@app.get("/positions")
def page_positions_redirect(
    subject: str = "", region: str = "", stage: str = "", est: str = "",
    q: str = "", page: int = 1,
) -> RedirectResponse:
    """兼容旧链接。"""
    params = []
    for k, v in (("subject", subject), ("region", region), ("stage", stage),
                 ("est", est), ("q", q)):
        if v:
            params.append("%s=%s" % (k, quote(v)))
    if page > 1:
        params.append("page=%d" % page)
    return RedirectResponse("/" + ("?" + "&".join(params) if params else ""))


@app.get("/announcements", response_class=HTMLResponse)
def page_announcements(
    request: Request,
    doc_type: str = "招聘",
    region: str = "",
    q: str = "",
) -> HTMLResponse:
    where = ["1=1"]
    params: List[Any] = []

    # 默认只看招聘类，且只要教师相关（医院/公务员/招生考试全部排除）
    where.append("relevant = 1")
    where.append("COALESCE(published_at,'') >= ?")
    params.append(MIN_PUBLISHED)
    if doc_type == "招聘":
        where.append("doc_type IN ('招聘公告','更正/补充')")
    elif doc_type == "进展":
        where.append("doc_type IN ('面试/复审','体检/考察','准考证','成绩/分数线','拟聘公示')")
    elif doc_type:
        where.append("doc_type = ?")
        params.append(doc_type)

    if region:
        where.append("region = ?")
        params.append(region)
    if q:
        where.append("(title LIKE ? OR body LIKE ?)")
        params += ["%" + q + "%", "%" + q + "%"]

    rows = db.rows(
        """SELECT id, title, region, published_at, doc_type, category, url, unit,
                  relevant, is_establishment, headcount, attach_count, first_seen_at
           FROM announcement WHERE """
        + " AND ".join(where)
        + " ORDER BY COALESCE(published_at,'') DESC, id DESC LIMIT 200",
        params,
    )
    for r in rows:
        r["days_ago"] = fmt_days(r.get("published_at"))
        r["is_new"] = (r["days_ago"] or -99) >= -2
        r["changes"] = db.scalar(
            "SELECT COUNT(*) FROM change_log WHERE announcement_id=?", (r["id"],)
        )

    ctx = base_ctx(request, "announcements")
    ctx.update(
        {
            "rows": rows,
            "f": {"doc_type": doc_type, "region": region, "q": q},
        }
    )
    return templates.TemplateResponse(request, "announcements.html", ctx)


@app.get("/calendar", response_class=HTMLResponse)
def page_calendar(request: Request, ym: str = "") -> HTMLResponse:
    """月视图考试日历，含同日冲突提醒。"""
    if ym and len(ym) == 7:
        year, month = int(ym[:4]), int(ym[5:7])
    else:
        t = datetime.date.today()
        year, month = t.year, t.month

    first = datetime.date(year, month, 1)
    next_month = datetime.date(year + (month == 12), (month % 12) + 1, 1)
    last = next_month - datetime.timedelta(days=1)

    events = db.rows(
        """
        SELECT e.kind, e.start_date, e.end_date, e.place, a.id AS ann_id, a.title, a.region
        FROM exam_event e JOIN announcement a ON a.id=e.announcement_id
        WHERE e.start_date <= ? AND COALESCE(e.end_date, e.start_date) >= ?
          AND a.relevant=1 AND COALESCE(a.published_at,'') >= ?
        ORDER BY e.start_date
        """,
        (last.isoformat(), first.isoformat(), MIN_PUBLISHED),
    )

    by_day: Dict[str, List[Dict[str, Any]]] = {}
    for e in events:
        by_day.setdefault(e["start_date"], []).append(e)

    # 冲突：同一天有 >=2 场笔试
    conflicts = []
    for day, evs in by_day.items():
        written = [e for e in evs if e["kind"] == "笔试"]
        if len(written) >= 2:
            conflicts.append({"date": day, "list": written})

    # 构建日历网格（周一为第一天）
    start_pad = (first.weekday()) % 7
    cells: List[Dict[str, Any]] = []
    for _ in range(start_pad):
        cells.append({"empty": True})
    d = first
    while d <= last:
        key = d.isoformat()
        cells.append(
            {
                "empty": False,
                "day": d.day,
                "date": key,
                "is_today": key == today(),
                "events": by_day.get(key, []),
            }
        )
        d += datetime.timedelta(days=1)
    while len(cells) % 7:
        cells.append({"empty": True})

    prev_ym = "%04d-%02d" % (year - (month == 1), (month - 2) % 12 + 1)
    next_ym = "%04d-%02d" % (year + (month == 12), (month % 12) + 1)

    ctx = base_ctx(request, "calendar")
    ctx.update(
        {
            "cells": cells,
            "year": year,
            "month": month,
            "ym": "%04d-%02d" % (year, month),
            "prev_ym": prev_ym,
            "next_ym": next_ym,
            "conflicts": conflicts,
            "event_count": len(events),
        }
    )
    return templates.TemplateResponse(request, "calendar.html", ctx)


@app.get("/sources", response_class=HTMLResponse)
def page_sources(request: Request) -> HTMLResponse:
    rows = db.rows(
        """SELECT s.*, (SELECT COUNT(*) FROM announcement a WHERE a.source_id=s.id) AS ann_count
           FROM source s ORDER BY s.enabled DESC, s.region, s.name"""
    )
    for r in rows:
        r["is_stale"] = False
        if r.get("last_ok_at"):
            try:
                dt = datetime.datetime.fromisoformat(r["last_ok_at"])
                r["is_stale"] = (datetime.datetime.now() - dt).total_seconds() > 6 * 3600
            except ValueError:
                pass
    logs = db.rows(
        "SELECT * FROM crawl_log ORDER BY id DESC LIMIT 30"
    )
    ctx = base_ctx(request, "sources")
    ctx.update({"rows": rows, "logs": logs})
    return templates.TemplateResponse(request, "sources.html", ctx)


import re as _re


def _pick_sentence(text: str, pat: str, limit: int = 140) -> str:
    """从公告正文里摘一句符合条件的话（薪资待遇 / 报名方式）。

    公告里常把小标题单独成行（如 “2.报名方式”），真正内容在下一行；
    命中标题行时自动取下一行正文。
    """
    segs = [s.strip() for s in _re.split(r"[。；\n]", text or "") if s.strip()]
    for i, seg in enumerate(segs):
        if not (4 <= len(seg) <= 180 and _re.search(pat, seg)):
            continue
        # 去掉编号后的长度很短 → 当成小标题，取下一句
        bare = _re.sub(r"^[\s\d一二三四五六七八九十（）()、.．\-—]+", "", seg)
        if len(bare) <= 10 and i + 1 < len(segs):
            nxt = segs[i + 1]
            if 4 <= len(nxt) <= 180 and not _re.match(r"^[\d一二三四五六七八九十]+[、.．]", nxt):
                return nxt[:limit]
            continue
        return seg[:limit]
    return ""


@app.get("/position/{pid}", response_class=HTMLResponse)
def page_position(request: Request, pid: int, from_: str = Query("", alias="from")) -> HTMLResponse:
    """单个岗位详情页（点岗位卡片进入）。"""
    p = db.one(
        """SELECT p.*, a.id AS ann_id, a.title, a.unit, a.url, a.published_at,
                  a.doc_type, a.is_establishment, a.body, a.source_id,
                  a.headcount AS ann_headcount
           FROM position p JOIN announcement a ON a.id = p.announcement_id
           WHERE p.id = ?""",
        (pid,),
    )
    if not p:
        return HTMLResponse("<h1>岗位不存在</h1>", status_code=404)

    events = db.rows(
        "SELECT * FROM exam_event WHERE announcement_id=? ORDER BY start_date", (p["ann_id"],)
    )
    apply_start = apply_end = written_date = written_place = ""
    for e in events:
        if e["kind"] == "报名":
            apply_start = apply_start or e["start_date"] or ""
            apply_end = max(apply_end, e["end_date"] or e["start_date"] or "")
        elif e["kind"] == "笔试":
            written_date = written_date or e["start_date"] or ""
            written_place = written_place or e["place"] or ""

    body = p.get("body") or ""
    salary = _pick_sentence(body, r"待遇|薪酬|工资|年薪|薪资")
    signup = _pick_sentence(body, r"报名方式|网上报名|现场报名|报名系统|报名入口|邮箱")

    p["apply_start"] = apply_start
    p["apply_end"] = apply_end
    p["written_date"] = written_date
    p["written_place"] = written_place
    p["days_left"] = fmt_days(apply_end)
    p["salary"] = salary
    p["signup"] = signup
    p["region"] = p.get("region") or ""

    ctx = base_ctx(request, "positions")
    # 返回地址：从列表点进来时带上原列表的筛选/页码，返回到原位置
    back = from_ if from_ and from_.startswith("/") else "/"
    ctx.update({"p": p, "events": events, "back_url": back})
    return templates.TemplateResponse(request, "position.html", ctx)


@app.get("/announcement/{ann_id}", response_class=HTMLResponse)
def page_announcement(request: Request, ann_id: int) -> HTMLResponse:
    ann = db.one("SELECT * FROM announcement WHERE id=?", (ann_id,))
    if not ann:
        return HTMLResponse("<h1>公告不存在</h1>", status_code=404)

    positions = db.rows("SELECT * FROM position WHERE announcement_id=? ORDER BY subject", (ann_id,))
    events = db.rows(
        "SELECT * FROM exam_event WHERE announcement_id=? ORDER BY start_date", (ann_id,)
    )
    attachments = db.rows("SELECT * FROM attachment WHERE announcement_id=?", (ann_id,))
    changes = db.rows(
        "SELECT * FROM change_log WHERE announcement_id=? ORDER BY id DESC", (ann_id,)
    )

    ctx = base_ctx(request, "announcements")
    ctx.update(
        {
            "ann": ann,
            "positions": positions,
            "events": events,
            "attachments": attachments,
            "changes": changes,
        }
    )
    return templates.TemplateResponse(request, "announcement.html", ctx)


# ---------------------------------------------------------------- API
@app.get("/api/stats")
def api_stats() -> JSONResponse:
    return JSONResponse(
        {
            "announcements": db.scalar("SELECT COUNT(*) FROM announcement"),
            "positions": db.scalar("SELECT COUNT(*) FROM position"),
            "events": db.scalar("SELECT COUNT(*) FROM exam_event"),
            "sources": db.scalar("SELECT COUNT(*) FROM source"),
            "subjects": subject_summary(),
        }
    )


@app.get("/api/positions")
def api_positions(
    subject: str = "",
    region: str = "",
    stage: str = "",
    est: str = "",
    doc_type: str = "招聘公告",
    q: str = "",
    limit: int = Query(200, le=1000),
) -> JSONResponse:
    rows = query_positions(
        subject=subject, region=region, stage=stage, est=est,
        doc_type=doc_type, keyword=q, limit=limit,
    )
    return JSONResponse({"count": len(rows), "items": rows})


@app.get("/api/health")
def api_health() -> JSONResponse:
    return JSONResponse({"ok": True, "time": datetime.datetime.now().isoformat(timespec="seconds")})


# ---------------------------------------------------------------- 线索收录
class LeadIn(BaseModel):
    url: str = ""
    text: str = ""


@app.get("/ingest", response_class=HTMLResponse)
def page_ingest(request: Request) -> HTMLResponse:
    leads = db.rows(
        """SELECT id, title, region, published_at, url FROM announcement
           WHERE doc_type='线索' ORDER BY id DESC LIMIT 50"""
    )
    ctx = base_ctx(request, "ingest")
    ctx.update({"leads": leads})
    return templates.TemplateResponse(request, "ingest.html", ctx)


@app.post("/api/ingest")
def api_ingest(payload: LeadIn) -> JSONResponse:
    try:
        res = ingest.ingest(payload.url, payload.text)
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": "%s: %s" % (type(e).__name__, e)}, status_code=500)
    return JSONResponse(res)


@app.post("/api/collect")
def api_collect(limit: int = Query(0, ge=0, le=50)) -> JSONResponse:
    """手动触发一轮采集（在后台线程跑，避免请求超时）。"""
    import threading

    def _run() -> None:
        try:
            schedule.run_round()
        except Exception:
            pass

    threading.Thread(target=_run, daemon=True).start()
    return JSONResponse({"ok": True, "message": "采集已在后台启动，约 2-5 分钟后刷新页面查看"})


@app.on_event("startup")
def _startup() -> None:
    db.init_db()
    try:
        schedule.start()
    except Exception as e:  # noqa: BLE001
        print("调度启动失败：%s" % e)

    # 开机补跑：电脑关着错过 9:07 的轮次时，启动后如果距上次超过 36 小时就补跑一轮
    try:
        import threading

        last = db.scalar(
            "SELECT MAX(finished_at) FROM crawl_log WHERE source_id='__round__'"
        )
        stale = True
        if last:
            try:
                dt = datetime.datetime.fromisoformat(str(last))
                stale = (datetime.datetime.now() - dt).total_seconds() > 36 * 3600
            except ValueError:
                stale = True
        if stale:
            threading.Thread(target=schedule.run_round, daemon=True).start()
    except Exception as e:  # noqa: BLE001
        print("补跑检查失败：%s" % e)


@app.on_event("shutdown")
def _shutdown() -> None:
    schedule.shutdown()
