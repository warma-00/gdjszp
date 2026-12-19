# -*- coding: utf-8 -*-
"""重算考试时间节点（不重抓网络、不动岗位表）。

岗位由附件解析器（app.attach_run）负责，这里只重算 exam_event。
调完 extract 里的时间规则后跑一次即可：
    uv run python -m app.rebuild
"""
from __future__ import annotations

import sys

from . import db, extract


def main() -> int:
    db.init_db()
    anns = db.rows("SELECT id, title, body, published_at FROM announcement ORDER BY id")
    print("待重算公告：%d 条" % len(anns))

    total_ev = 0
    with db.connect() as conn:
        for a in anns:
            body = a["body"] or ""
            title = a["title"] or ""
            year = 0
            if a["published_at"]:
                try:
                    year = int(str(a["published_at"])[:4])
                except ValueError:
                    year = 0
            title_events = extract.events_from_title(title, year)
            body_events = extract.extract_events(body)
            kinds_in_title = {(e["kind"], e["start_date"]) for e in title_events}
            events = title_events + [
                e for e in body_events if (e["kind"], e["start_date"]) not in kinds_in_title
            ]
            conn.execute("DELETE FROM exam_event WHERE announcement_id=?", (a["id"],))
            for e in events:
                conn.execute(
                    """INSERT INTO exam_event (announcement_id, kind, start_date, end_date, place, note)
                       VALUES (?,?,?,?,?,?)""",
                    (a["id"], e["kind"], e["start_date"], e["end_date"], e["place"], e["note"]),
                )
                total_ev += 1
        conn.commit()

    print("重算完成：考试节点 %d 条（岗位未改动，需重解析请跑 app.attach_run --force）" % total_ev)
    return 0


if __name__ == "__main__":
    sys.exit(main())
