# -*- coding: utf-8 -*-
"""批量解析已入库的附件岗位表，把学科 / 人数 / 要求写进 position 表。

这是「显示招聘学科、要求、人数」的关键一步：正文只写"详见附件"，
真正可筛选的数据在 xlsx/xls 岗位表里。

用法：
    uv run python -m app.attach_run                 # 解析所有未解析的附件
    uv run python -m app.attach_run --ann 4         # 只解析某条公告
    uv run python -m app.attach_run --limit 10      # 最多处理 10 个附件
"""
from __future__ import annotations

import argparse
import re
import sys
import time
from typing import Any, Dict, List, Optional

import httpx

from . import attach, db, net

DELAY = 1.0


def _fallback_school(title: str, unit: str, region: str) -> str:
    """岗位表没写学校时，用公告单位/标题里能看出的单位名兜底。"""
    if unit:
        return unit[:60]
    t = title or ""
    # 去掉“2026至2027学年度”“2026年”这类时间前缀
    t = re.sub(r"20\d{2}\s*[至\-—~]\s*20\d{2}\s*学年度?", "", t)
    t = re.sub(r"20\d{2}\s*学年度?", "", t)
    t = re.sub(r"20\d{2}\s*年?", "", t)
    t = re.sub(r"^学年度?", "", t)
    t = re.split(r"招聘|公开选聘|选聘|选调|引进|公开|事业编制|招教", t)[0].strip(" ，,。、")
    if 2 <= len(t) <= 24:
        return t
    return region or ""


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="解析附件岗位表")
    ap.add_argument("--ann", type=int, help="只处理指定公告 id")
    ap.add_argument("--limit", type=int, help="最多处理多少个附件")
    ap.add_argument("--force", action="store_true", help="已解析过的也重新解析")
    args = ap.parse_args(argv)

    db.init_db()

    where = ["a.ftype IN ('xlsx','xls','pdf')"]
    params: List[Any] = []
    # 只解析真正的招聘公告。拟聘公示/成绩公告的附件是人员名单（含身份证号），
    # 既不是岗位表，也不应该入库。
    where.append("n.doc_type = '招聘公告'")
    if args.ann:
        where.append("a.announcement_id = ?")
        params.append(args.ann)
    if not args.force:
        where.append("a.parsed = 0")

    sql = (
        "SELECT a.*, n.unit, n.title, n.region FROM attachment a "
        "JOIN announcement n ON n.id = a.announcement_id "
        "WHERE " + " AND ".join(where) + " ORDER BY a.announcement_id, a.id"
    )
    atts = db.rows(sql, params)
    if args.limit:
        atts = atts[: args.limit]

    print("待解析附件：%d 个" % len(atts))
    if not atts:
        return 0

    # 同一公告的多个附件要合并后一次性写入，否则后一个附件会覆盖前一个
    by_ann: Dict[int, List[Dict[str, Any]]] = {}
    for a in atts:
        by_ann.setdefault(a["announcement_id"], []).append(a)

    total_rows = 0
    ok_ann = 0

    with net.client(headers={"User-Agent": attach.UA}, follow_redirects=True) as client:
        for ann_id, items in by_ann.items():
            merged: List[Dict[str, Any]] = []
            seen = set()
            for att in items:
                try:
                    rows = attach.process_attachment(client, att)
                except Exception as e:  # noqa: BLE001
                    print("  [公告%s] %s 解析异常：%s" % (ann_id, att["filename"][:30], e))
                    rows = []

                for r in rows:
                    key = (r["subject"], r["stage"], r["school"], r["headcount"], r["post_name"], r.get("code", ""))
                    if key in seen:
                        continue
                    seen.add(key)
                    merged.append(r)

                with db.connect() as conn:
                    conn.execute("UPDATE attachment SET parsed=1 WHERE id=?", (att["id"],))
                    conn.commit()

                time.sleep(DELAY)

            if not merged:
                continue

            # 学校名缺失时用公告发布单位兜底；但连人数都没有的空行直接丢弃
            unit = items[0].get("unit") or ""
            title = items[0].get("title") or ""
            region = items[0].get("region") or ""
            kept = []
            for r in merged:
                if not r["school"]:
                    if not r.get("headcount"):
                        continue
                    r["school"] = _fallback_school(title, unit, region)
                kept.append(r)
            merged = kept
            if not merged:
                continue

            n = attach.apply_to_db(ann_id, merged)
            total_rows += n
            ok_ann += 1
            title = (items[0].get("title") or "")[:34]
            print("  [公告%-3s] %-36s → %d 个岗位" % (ann_id, title, n))

    # 有 xlsx/xls 岗位表附件的公告，只认附件解析结果；
    # 把之前从正文猜的岗位（低置信度）删掉，避免“63 名音乐舞蹈”这类错误。
    with db.connect() as conn:
        cur = conn.execute(
            """DELETE FROM position
               WHERE confidence <= 0.5
                 AND announcement_id IN (
                   SELECT DISTINCT announcement_id FROM attachment WHERE ftype IN ('xls','xlsx','pdf')
                 )"""
        )
        conn.commit()
        if cur.rowcount:
            print("清理正文猜测的岗位：%d 行" % cur.rowcount)

    print("\n完成：%d 条公告共解析出 %d 个岗位行" % (ok_ann, total_rows))

    print("\n学科分布：")
    for r in db.rows(
        "SELECT subject, COUNT(*) n, SUM(COALESCE(headcount,0)) people "
        "FROM position WHERE subject<>'' GROUP BY subject ORDER BY n DESC"
    ):
        print("  %-10s %3d 个岗位  合计 %d 人" % (r["subject"], r["n"], r["people"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
