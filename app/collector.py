# -*- coding: utf-8 -*-
"""采集层：列表页抓取 → 增量判定 → 详情解析 → 入库。

用法：
    uv run python -m app.collect            # 全量跑一遍（按配置的 pages）
    uv run python -m app.collect --limit 5  # 每个源最多处理 5 条，调试用
    uv run python -m app.collect --source gz_jyj_zsks
"""
from __future__ import annotations

import argparse
import datetime
import pathlib
import re
import sys
import time
from typing import Any, Dict, List, Optional
from urllib.parse import urljoin

import httpx
import yaml
from bs4 import BeautifulSoup

from . import db, extract, net
from . import subject as subj

ROOT = pathlib.Path(__file__).resolve().parent.parent
CONF = ROOT / "config" / "sources.yaml"

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
HEADERS = {
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9",
}
DELAY = 1.0  # 站点限速：每秒 1 个请求，别把人家服务器打崩

RELEVANT_KW = re.compile(r"教师|教育|学校|幼儿园|学院|教职员|师资")


def now() -> str:
    return datetime.datetime.now().isoformat(timespec="seconds")


def load_sources() -> List[Dict[str, Any]]:
    data = yaml.safe_load(CONF.read_text(encoding="utf-8"))
    defaults = data.get("defaults") or {}
    out = []
    for s in data["sources"]:
        item = dict(defaults)
        item.update(s)
        out.append(item)
    return out


def make_client() -> httpx.Client:
    # 有些环境的 NO_PROXY 写法（如 [::1]）会让 httpx 解析代理时抛 InvalidURL，
    # net.client 会兜底退回直连，别让整轮采集挂掉。
    return net.client(headers=HEADERS, timeout=30.0, follow_redirects=True)


def get_html(client: httpx.Client, url: str) -> str:
    r = client.get(url)
    r.raise_for_status()
    return extract.decode(r.content, r.headers)


def page_url(base: str, n: int, pattern: str = "") -> str:
    if n <= 1:
        return base
    if pattern:
        return base.rstrip("/") + "/" + pattern.format(n=n)
    if base.endswith("index.html"):
        return base[: -len("index.html")] + "index_%d.html" % n
    if base.endswith("/"):
        return base + "index_%d.html" % n
    return base


def parse_list(html: str, page: str, href_pattern: str) -> List[Dict[str, Any]]:
    """从列表页抽出 (标题, 链接, 发布日期)。政务站结构差异大，用 heuristics 兜底。"""
    soup = extract.to_soup(html)
    rx = re.compile(href_pattern)
    items: List[Dict[str, Any]] = []
    seen = set()

    for a in soup.find_all("a", href=True):
        href = a["href"]
        if href.startswith("javascript") or href.startswith("#"):
            continue
        url = urljoin(page, href)
        if not rx.search(url):
            continue
        if url.rstrip("/").endswith("index.html"):   # 栏目页/首页不是公告
            continue
        title = (a.get("title") or a.get_text(" ", strip=True) or "").strip()
        title = re.sub(r"\s+", " ", title)
        if len(title) < 6:
            continue
        if url in seen:
            continue

        published = ""
        node: Any = a
        for _ in range(4):
            node = node.parent
            if node is None:
                break
            m = extract.DATE_RE.search(node.get_text(" ", strip=True))
            if m:
                published = extract.norm_date(m.groups())
                break

        seen.add(url)
        items.append({"url": url, "title": title, "published_at": published})

    return items


def upsert_source(conn: Any, src: Dict[str, Any]) -> None:
    conn.execute(
        """INSERT INTO source (id, name, region, url, href_pattern, pages, enabled)
           VALUES (?,?,?,?,?,?,?)
           ON CONFLICT(id) DO UPDATE SET
             name=excluded.name, region=excluded.region, url=excluded.url,
             href_pattern=excluded.href_pattern, pages=excluded.pages, enabled=excluded.enabled""",
        (
            src["id"],
            src["name"],
            src.get("region", ""),
            src["url"],
            src.get("href_pattern", ""),
            int(src.get("pages", 1)),
            1 if src.get("enabled", True) else 0,
        ),
    )


def build_positions(detail: Dict[str, Any], aggregator: bool = False) -> List[Dict[str, Any]]:
    """把一条公告拆成可筛选的岗位行。

    政府官网：附件岗位表是主数据源，正文只做补充。
    转载站（中公等）：没有附件，但标题里往往写了学科与人数，
    按标题生成一行「线索」，标清置信度低，提醒核对原文。
    """
    if detail.get("category") != "招聘公告":
        return []

    if aggregator:
        title = detail.get("title") or ""
        # 转载站只在标题明确写“教师”时才生成岗位线索，
        # 避免把“星海音乐学院”这类校名里的“音乐”误当成学科。
        if not re.search(r"教师|老师|教员|任教", title):
            return []
        subs = subj.detect_subjects(title)
        if not subs:
            return []
        stage = subj.detect_stage(title)
        hc = detail.get("headcount_title")
        rows: List[Dict[str, Any]] = []
        for s in subs:
            rows.append(
                {
                    "subject": s,
                    "stage": stage,
                    "school": "",
                    "headcount": hc if len(subs) == 1 else None,
                    "education": "",
                    "major": "",
                    "age": "",
                    "cert": "",
                    "note": "转载信息，人数与要求请核对官方原文",
                    "confidence": 0.4,
                }
            )
        return rows

    text = detail["title"] + "\n" + detail["body"][:8000]
    req = detail["requirements"]
    hc = detail["headcount"]

    pairs: List[Tuple[str, str]] = []
    for seg in re.split(r"[。；;\n]", text):
        seg = seg.strip()
        if not seg or not subj.is_subject_position(seg):
            continue
        clean = seg
        for noise in subj.NOISE_PHRASES:
            clean = clean.replace(noise, "")
        subs = subj.detect_subjects(clean)
        if not subs:
            continue
        stage = subj.detect_stage(clean)
        for s in subs:
            if (s, stage) not in pairs:
                pairs.append((s, stage))

    if not pairs:
        return []

    if len(pairs) == 1:
        s, stage = pairs[0]
        return [
            {
                "subject": s,
                "stage": stage,
                "school": "",
                # 正文里抽到的学科只是公告级线索，人数不能取公告总数（那是全学科合计）
                "headcount": None,
                "education": req["education"],
                "major": req["major"],
                "age": req["age"],
                "cert": req["cert"],
                "note": "人数见岗位表附件或原文",
                "confidence": 0.3,
            }
        ]

    # 多学科公告：每条学科一行，人数留空（真实人数在附件岗位表里）
    rows = []
    for s, stage in pairs:
        rows.append(
            {
                "subject": s,
                "stage": stage,
                "school": "",
                "headcount": None,
                "education": req["education"],
                "major": req["major"],
                "age": req["age"],
                "cert": req["cert"],
                "note": "多学科公告，人数见岗位表附件",
                "confidence": 0.35,
            }
        )
    return rows


def title_key(title: str) -> str:
    """标题指纹：去标点、去空格、去括号内容，用于判断是否同一条公告。

    官方站和转载站对同一条公告的标题往往只差标点或后缀，
    用这个指纹去重，避免同一个岗位在页面上出现两次。
    """
    t = title or ""
    t = re.sub(r"[（(【\[].{0,20}?[）)】\]]", "", t)   # 去掉括号补充说明
    t = re.sub(r"[\s　·—\-_,，。：:；;、|｜/\\“”\"'’‘]", "", t)
    t = re.sub(r"(第[一二三四五六七八九十\d]+批|公告|简章|通知|公示)+$", "", t)
    return t[:40]


def save(conn: Any, src: Dict[str, Any], item: Dict[str, Any], detail: Dict[str, Any]) -> bool:
    """返回 True 表示是新公告。"""
    existing = conn.execute(
        "SELECT id, body_hash FROM announcement WHERE url=?", (item["url"],)
    ).fetchone()

    title = detail["title"] or item["title"]
    kind = detail.get("category") or "其他"

    # 只要广东的公告（转载站是全国站，会混进山东、湖南等外省招聘）
    if not extract.is_guangdong(title):
        return False

    # 只入库招聘流程相关的公告。
    # 比赛、评选、课题、招生考试、培训通知这类“其他”公告对备考无用，
    # 抓下来只会把页面堆乱，直接丢弃。
    if kind == "其他":
        return False

    teacher = extract.is_teacher_related(title, detail["body"][:1200])

    # 跨站去重：同一条公告在官方站和转载站都抓到，只留先入库的那条
    key = title_key(title)
    dup = conn.execute(
        "SELECT id FROM announcement WHERE title_key=? AND url<>?", (key, item["url"])
    ).fetchone()
    if dup:
        return False
    is_est = subj.detect_establishment(detail["head_text"] or detail["body"][:1200])
    # 地区：标题点名的地市优先，否则用数据源自身归属（避免正文顺带提到地名就误判）
    region = (
        subj.detect_region(title, "")
        or src.get("region", "")
        or subj.detect_region(detail["body"], "")
    )

    if kind == "招聘公告":
        if is_est == 1:
            category = "教师编制" if teacher else "事业单位编制"
        elif is_est == 0:
            category = "教育系统（非编）" if teacher else "非编岗位"
        else:
            category = "教师招聘" if teacher else "事业单位招聘"
    else:
        category = kind
    relevant = 1 if teacher else 0
    # 人数：优先用标题（转载站标题写法很准）；
    # 正文人数只对政府官网可信，转载站页面里一堆无关数字（导航、推荐阅读），不能用。
    if detail.get("headcount_title"):
        headcount = detail["headcount_title"]
    elif not src.get("aggregator"):
        headcount = detail.get("headcount_body") or detail.get("headcount")
    else:
        headcount = None

    published = detail["published_at"] or item["published_at"]
    atts = detail["attachments"]

    if existing:
        conn.execute(
            """UPDATE announcement SET title=?, title_key=?, unit=?, region=?, published_at=?, doc_type=?,
                   category=?, relevant=?, is_establishment=?, headcount=?, body=?, body_hash=?,
                   attach_count=?, first_seen_at=COALESCE(first_seen_at, ?), updated_at=?
               WHERE id=?""",
            (
                title,
                key,
                detail["unit"],
                region,
                published,
                kind,
                category,
                relevant,
                is_est,
                headcount,
                detail["body"][:60000],
                detail["body_hash"],
                len(atts),
                now(),
                now(),
                existing["id"],
            ),
        )
        ann_id = existing["id"]
        if existing["body_hash"] and existing["body_hash"] != detail["body_hash"]:
            conn.execute(
                "INSERT INTO change_log (announcement_id, kind, detail, created_at) VALUES (?,?,?,?)",
                (ann_id, "正文变更", "公告内容有更新（可能为补充/更正公告）", now()),
            )
        # 重建从属数据
        conn.execute("DELETE FROM position WHERE announcement_id=?", (ann_id,))
        conn.execute("DELETE FROM exam_event WHERE announcement_id=?", (ann_id,))
        conn.execute("DELETE FROM attachment WHERE announcement_id=?", (ann_id,))
        is_new = False
    else:
        cur = conn.execute(
            """INSERT INTO announcement
               (source_id, url, title, title_key, unit, region, published_at, doc_type, category, relevant,
                is_establishment, headcount, body, body_hash, attach_count, confidence,
                first_seen_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                src["id"],
                item["url"],
                title,
                key,
                detail["unit"],
                region,
                published,
                kind,
                category,
                relevant,
                is_est,
                headcount,
                detail["body"][:60000],
                detail["body_hash"],
                len(atts),
                0.6 if headcount else 0.4,
                now(),
                now(),
            ),
        )
        ann_id = cur.lastrowid
        is_new = True

    for p in build_positions(detail, aggregator=bool(src.get("aggregator"))):
        conn.execute(
            """INSERT INTO position (announcement_id, subject, stage, school, headcount,
                   education, major, age, cert, note, confidence)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (
                ann_id,
                p["subject"],
                p["stage"],
                p["school"],
                p["headcount"],
                p["education"],
                p["major"],
                p["age"],
                p["cert"],
                p["note"],
                p["confidence"],
            ),
        )

    for e in detail["events"]:
        conn.execute(
            """INSERT INTO exam_event (announcement_id, kind, start_date, end_date, place, note)
               VALUES (?,?,?,?,?,?)""",
            (ann_id, e["kind"], e["start_date"], e["end_date"], e["place"], e["note"]),
        )

    for a in atts:
        conn.execute(
            "INSERT INTO attachment (announcement_id, url, filename, ftype) VALUES (?,?,?,?)",
            (ann_id, a["url"], a["filename"], a["ftype"]),
        )

    return is_new


def collect_source(client: httpx.Client, src: Dict[str, Any], limit: Optional[int] = None) -> Dict[str, Any]:
    started = now()
    new_count = 0
    err = ""
    seen = 0

    pages = int(src.get("pages", 1))
    existing_urls = set()

    with db.connect() as conn:
        upsert_source(conn, src)
        for r in conn.execute("SELECT url FROM announcement").fetchall():
            existing_urls.add(r["url"])
        conn.commit()

    list_items: List[Dict[str, Any]] = []
    try:
        for n in range(1, pages + 1):
            url = page_url(src["url"], n, src.get("page_pattern", ""))
            html = get_html(client, url)
            got = parse_list(html, url, src["href_pattern"])
            if not got:
                break
            new_on_page = [g for g in got if g["url"] not in existing_urls]
            list_items.extend(new_on_page)
            # 增量：第 1 页之后如果没新东西，就不用再翻页了
            if n >= 1 and not new_on_page:
                break
            time.sleep(DELAY)
    except Exception as e:  # noqa: BLE001
        err = "%s: %s" % (type(e).__name__, e)

        with db.connect() as conn:
            conn.execute(
                "UPDATE source SET last_run_at=?, last_error=? WHERE id=?", (now(), err, src["id"])
            )
            conn.execute(
                "INSERT INTO crawl_log (source_id, started_at, finished_at, new_count, err_count, message)"
                " VALUES (?,?,?,?,?,?)",
                (src["id"], started, now(), 0, 1, err),
            )
            conn.commit()
        return {"source": src["name"], "new": 0, "error": err}

    if limit:
        list_items = list_items[:limit]

    with db.connect() as conn:
        for item in list_items:
            seen += 1
            try:
                html = get_html(client, item["url"])
                detail = extract.parse_detail(html, item["url"], src.get("region", ""))
                if save(conn, src, item, detail):
                    new_count += 1
                conn.commit()
            except Exception as e:  # noqa: BLE001
                err = "%s: %s" % (type(e).__name__, e)
                conn.rollback()
                continue
            time.sleep(DELAY)

        conn.execute(
            "UPDATE source SET last_run_at=?, last_ok_at=?, last_error=?, new_count=? WHERE id=?",
            (now(), now() if not err else None, err, new_count, src["id"]),
        )
        conn.execute(
            "INSERT INTO crawl_log (source_id, started_at, finished_at, new_count, err_count, message)"
            " VALUES (?,?,?,?,?,?)",
            (src["id"], started, now(), new_count, 1 if err else 0, err),
        )
        conn.commit()

    return {"source": src["name"], "scanned": seen, "new": new_count, "error": err}


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="广东教师招聘公告采集")
    ap.add_argument("--source", help="只跑指定 source id")
    ap.add_argument("--limit", type=int, help="每个源最多处理多少条详情")
    args = ap.parse_args(argv)

    db.init_db()
    sources = load_sources()
    if args.source:
        sources = [s for s in sources if s["id"] == args.source]
        if not sources:
            print("找不到 source: %s" % args.source)
            return 1
    sources = [s for s in sources if s.get("enabled", True)]

    total_new = 0
    with make_client() as client:
        for s in sources:
            res = collect_source(client, s, args.limit)
            total_new += res.get("new", 0)
            print(
                "[%-18s] 新增 %-3d 扫描 %-3d %s"
                % (
                    res["source"][:18],
                    res.get("new", 0),
                    res.get("scanned", 0),
                    ("错误: " + res["error"]) if res.get("error") else "",
                )
            )
    print("完成，共新增 %d 条公告" % total_new)
    return 0


if __name__ == "__main__":
    sys.exit(main())
