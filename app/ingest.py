# -*- coding: utf-8 -*-
"""小红书等社媒线索的「一键收录」。

为什么不做后台自动爬：
  1. 小红书 robots.txt 对通用爬虫是 Disallow: /，自动轮询明确违反；
  2. 搜索页必须登录，接口有动态签名，适配器寿命以周计，且会触发风控封号；
  3. 笔记里常有手机号、微信、身份证照片，批量抓取涉及个人信息合规。

所以改成「用户主动收录」：你看到有用的帖子，把链接或正文丢进来，
系统只处理你主动提供的那一条，结构化后入库，并打上「线索」标签。

线索与官方公告的关系：
  线索 = 早知道，但未经官方确认；
  官方公告 = 可依据。
  系统会自动把线索挂到匹配的官方公告上（同地区 + 同学科 + 时间窗）。
"""
from __future__ import annotations

import datetime
import hashlib
import re
from typing import Any, Dict, List, Optional

import httpx

from . import db, extract, net
from . import subject as subj

SOURCE_ID = "xiaohongshu"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

SHORTLINK = re.compile(r"https?://xhslink\.com/\S+")
NOTE_URL = re.compile(r"https?://(?:www\.)?xiaohongshu\.com/(?:explore|discovery/item)/\w+")


def ensure_source() -> None:
    with db.connect() as conn:
        conn.execute(
            """INSERT INTO source (id, name, region, url, href_pattern, pages, enabled)
               VALUES (?,?,?,?,?,?,?)
               ON CONFLICT(id) DO NOTHING""",
            (
                SOURCE_ID,
                "小红书 · 人工收录线索",
                "广东省",
                "https://www.xiaohongshu.com/",
                "",
                0,
                0,
            ),
        )
        conn.commit()


def extract_url(text: str) -> str:
    text = (text or "").strip()
    m = NOTE_URL.search(text)
    if m:
        return m.group(0)
    m = SHORTLINK.search(text)
    if m:
        return m.group(0)
    if text.startswith("http"):
        return text.split()[0]
    return ""


def resolve_shortlink(client: httpx.Client, url: str) -> str:
    """xhslink.com 短链跟随跳转拿到真实笔记地址。"""
    if "xhslink.com" not in url:
        return url
    try:
        r = client.get(url, timeout=20.0)
        return str(r.url)
    except Exception:
        return url


def fetch_note(client: httpx.Client, url: str) -> Dict[str, str]:
    """尝试取笔记页的标题和描述。

    未登录时小红书只返回有限内容，取不到就交给用户粘贴正文，
    不做任何绕过登录或风控的处理。
    """
    try:
        r = client.get(url, timeout=25.0, follow_redirects=True)
        if r.status_code != 200:
            return {"title": "", "desc": "", "error": "HTTP %d" % r.status_code}
        html = r.text
        meta = {}
        for m in re.finditer(
            r'<meta[^>]+(?:name|property)=["\']([^"\']+)["\'][^>]+content=["\']([^"\']*)["\']',
            html,
            re.I,
        ):
            meta[m.group(1).lower()] = m.group(2)
        title = meta.get("og:title") or meta.get("twitter:title") or ""
        desc = meta.get("og:description") or meta.get("description") or meta.get("keywords") or ""
        # 页面里常有 __INITIAL_STATE__，取标题兜底
        if not title:
            m = re.search(r'"title"\s*:\s*"([^"]{4,80})"', html)
            if m:
                title = m.group(1)
        return {"title": title.strip(), "desc": desc.strip(), "error": ""}
    except Exception as e:  # noqa: BLE001
        return {"title": "", "desc": "", "error": "%s: %s" % (type(e).__name__, e)}


def save_lead(url: str, title: str, text: str, note: str = "") -> Dict[str, Any]:
    """把一条线索写入 announcement，doc_type 标记为「线索」。"""
    ensure_source()

    title = re.sub(r"\s+", " ", title or "").strip() or "小红书线索"
    body = (text or "").strip()
    scope = title + "\n" + body

    region = subj.detect_region(scope, "")
    subs = subj.detect_subjects(subj.context_text(scope))
    stage = subj.detect_stage(subj.context_text(scope))
    est = subj.detect_establishment(scope)
    # 人数只在正文里数，避免标题与正文重复计入（标题常是正文第一句）
    count_scope = body or title
    hc = extract.extract_headcount(count_scope)
    per_subject = subj.extract_subject_counts(count_scope)
    events = extract.extract_events(body)
    today = datetime.date.today().isoformat()

    url_key = url or ("lead:" + hashlib.sha256(scope.encode("utf-8")).hexdigest()[:16])

    with db.connect() as conn:
        cur = conn.execute(
            """INSERT INTO announcement
               (source_id, url, title, unit, region, published_at, doc_type, category, relevant,
                is_establishment, headcount, body, body_hash, attach_count, confidence,
                first_seen_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(url) DO UPDATE SET
                 title=excluded.title, body=excluded.body, updated_at=excluded.updated_at""",
            (
                SOURCE_ID,
                url_key,
                title[:200],
                "小红书",
                region,
                today,
                "线索",
                "小红书线索",
                1,
                est,
                hc,
                body[:20000],
                extract.hash_text(scope),
                0,
                0.3,
                today,
                today,
            ),
        )
        ann_id = cur.lastrowid
        if ann_id is None:
            row = conn.execute("SELECT id FROM announcement WHERE url=?", (url_key,)).fetchone()
            ann_id = row["id"] if row else None

        if ann_id:
            conn.execute("DELETE FROM position WHERE announcement_id=?", (ann_id,))
            conn.execute("DELETE FROM exam_event WHERE announcement_id=?", (ann_id,))
            for s in subs:
                conn.execute(
                    """INSERT INTO position (announcement_id, subject, stage, school, headcount,
                           education, major, age, cert, note, confidence)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        ann_id, s, stage, "", per_subject.get(s),
                        "", "", "", "", "线索，待官方确认", 0.25,
                    ),
                )
            for e in events:
                conn.execute(
                    """INSERT INTO exam_event (announcement_id, kind, start_date, end_date, place, note)
                       VALUES (?,?,?,?,?,?)""",
                    (ann_id, e["kind"], e["start_date"], e["end_date"], e["place"], e["note"]),
                )
        conn.commit()

    matched = match_official(region, subs)
    return {
        "announcement_id": ann_id,
        "url": url_key,
        "title": title,
        "region": region,
        "subjects": subs,
        "stage": stage,
        "headcount": hc,
        "per_subject": per_subject,
        "is_establishment": est,
        "matched_official": matched,
        "note": note,
    }


def match_official(region: str, subs: List[str], days: int = 120) -> List[Dict[str, Any]]:
    """交叉验证：找同地区、同学科、近期窗口内的官方招聘公告。"""
    if not subs:
        return []
    since = (datetime.date.today() - datetime.timedelta(days=days)).isoformat()
    placeholders = ",".join("?" * len(subs))
    params: List[Any] = list(subs) + [since]
    sql = (
        "SELECT DISTINCT a.id, a.title, a.region, a.published_at, a.url "
        "FROM announcement a JOIN position p ON p.announcement_id=a.id "
        "WHERE p.subject IN (%s) AND a.doc_type='招聘公告' "
        "AND COALESCE(a.published_at,'') >= ?" % placeholders
    )
    if region:
        sql += " AND a.region = ?"
        params.append(region)
    sql += " ORDER BY COALESCE(a.published_at,'') DESC LIMIT 5"
    return db.rows(sql, params)


def ingest(raw_input: str, pasted_text: str = "") -> Dict[str, Any]:
    """入口：接受链接或纯文本，返回解析结果。"""
    raw_input = (raw_input or "").strip()
    pasted_text = (pasted_text or "").strip()

    url = extract_url(raw_input)
    title = ""
    desc = ""
    warn = ""

    if url:
        with net.client(headers={"User-Agent": UA}, follow_redirects=True) as client:
            real = resolve_shortlink(client, url)
            got = fetch_note(client, real)
            url = real
            title = got["title"]
            desc = got["desc"]
            if got["error"]:
                warn = "抓取笔记失败（%s），请把正文粘贴进来" % got["error"]
    elif raw_input and not pasted_text:
        # 没有链接，就把输入当正文
        pasted_text = raw_input

    if not pasted_text and not title:
        return {"ok": False, "error": warn or "没有可解析的内容，请提供链接或正文"}

    body = pasted_text or desc
    if not title:
        first_line = (body.splitlines()[0] if body else "").strip()
        title = first_line[:80] or "小红书线索"

    result = save_lead(url, title, body)
    result["ok"] = True
    if warn:
        result["warn"] = warn
    return result
