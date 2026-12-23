# -*- coding: utf-8 -*-
"""附件岗位表解析。

广东教师招聘的岗位信息几乎全在附件表格里，正文只写"详见附件"。
这个模块负责：下载附件 → 识别表头 → 列映射 → 每行转成一个岗位。

只处理 xlsx/xls（广东的岗位表 90% 是这两种）。doc/pdf 里的表格后续再补。
"""
from __future__ import annotations

import hashlib
import io
import os
import pathlib
import re

# httpx 解析 NO_PROXY 里的 [::1] 会报 InvalidURL，启动时先清掉
for _k in ("NO_PROXY", "no_proxy"):
    _v = os.environ.get(_k)
    if _v and "::1" in _v:
        os.environ[_k] = ",".join(x for x in _v.split(",") if "::1" not in x)
from typing import Any, Dict, List, Optional, Tuple

import httpx
import openpyxl

from . import db
from . import subject as subj

ROOT = pathlib.Path(__file__).resolve().parent.parent
CACHE = ROOT / "data" / "attachments"

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

# 表头列名 → 目标字段。顺序敏感：先匹配更具体的。
COLUMN_RULES: List[Tuple[str, str]] = [
    ("subject", r"学科|任教学科|岗位学科|科目|招聘学科|专业学科"),
    ("region", r"考区|工作地点|岗位所在地|所在地|工作地区|地区|城市"),
    ("stage", r"学段|岗位类别|学校类型|层次"),
    ("school", r"招聘单位|选调单位|用人单位|学校名称|单位名称|招聘学校|岗位所在单位"),
    ("code", r"岗位代码|职位代码|岗位编号|招聘岗位代码|岗位编码|岗位序号"),
    ("post_name", r"岗位名称|职位名称|招聘岗位|岗位职责任务|职责任务|岗位描述"),
    ("duty", r"岗位职责|工作职责|职责描述|职位描述|岗位简介"),
    ("headcount", r"招聘人数|选调人数|人数|计划数|招聘计划|需求人数|名额"),
    ("education", r"学历|学位要求|最低学历|学历要求"),
    ("major", r"专业要求|所学专业|专业名称|专业\b"),
    ("age", r"年龄|年龄要求"),
    ("cert", r"资格证|教师资格|执业资格|证书要求"),
    ("note", r"其他条件|备注|其他要求|说明"),
]

# 表头识别：一行里至少命中这么多个字段，才认为是表头行
MIN_HEADER_HITS = 3
HEADER_SCAN_ROWS = 12


def _norm(s: Any) -> str:
    if s is None:
        return ""
    return re.sub(r"\s+", "", str(s))


def _map_header(cells: List[str]) -> Dict[str, int]:
    """把一行表头映射成 {字段: 列号}。"""
    mapping: Dict[str, int] = {}
    major_cols: List[int] = []
    for idx, raw in enumerate(cells):
        text = _norm(raw)
        if not text or len(text) > 40:
            continue
        # 专业要求常按学历拆成多列（大专/本科/研究生），全部收集
        if re.search(r"专业要求|所学专业|专业名称", text):
            major_cols.append(idx)
            continue
        # “招聘单位主管部门”不是学校，跳过；否则会把“市教育局”当成学校名
        if "主管" in text:
            continue
        for field, pat in COLUMN_RULES:
            if field in mapping:
                continue
            if re.search(pat, text):
                mapping[field] = idx
                break
    if major_cols:
        mapping["major"] = major_cols[0]
        mapping["major_all"] = major_cols  # type: ignore[assignment]
    return mapping


# 名单类表格：表头出现这些列，说明是拟聘/成绩名单，里面是个人信息，不能当岗位表解析
LIST_HEADER = re.compile(r"身份证|准考证|姓名|总成绩|笔试成绩|面试成绩|拟聘|拟录用|排名")


def find_header(ws: Any) -> Optional[Tuple[int, Dict[str, int]]]:
    """在前若干行里找最像表头的一行。名单类表格直接排除。"""
    best: Optional[Tuple[int, Dict[str, int]]] = None
    best_hits = 0
    for r_idx, row in enumerate(ws.iter_rows(min_row=1, max_row=HEADER_SCAN_ROWS, values_only=True), start=1):
        cells = [_norm(c) for c in row]
        if sum(len(c) for c in cells) < 8:
            continue
        header_text = "".join(cells)
        # 含身份证/姓名/成绩列 → 人事名单，不是岗位表
        if LIST_HEADER.search(header_text):
            continue
        mapping = _map_header(cells)
        hits = len(mapping)
        if hits > best_hits:
            best_hits = hits
            best = (r_idx, mapping)
    if best and best_hits >= MIN_HEADER_HITS:
        r_idx, mapping = best
        # 多行表头合并：上行写“选调单位/选调人数”，下行写“岗位名称/学历条件”
        if r_idx >= 2:
            try:
                prev = next(ws.iter_rows(min_row=r_idx - 1, max_row=r_idx - 1, values_only=True))
                extra = _map_header([_norm(c) for c in prev])
                for k, v in extra.items():
                    if k == "major_all":
                        continue
                    if k not in mapping:
                        mapping[k] = v
            except Exception:
                pass
        return r_idx, mapping
    return None


def parse_int(v: Any) -> Optional[int]:
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return int(v) if 0 < v < 100000 else None
    m = re.search(r"\d+", str(v))
    if m:
        n = int(m.group(0))
        return n if 0 < n < 100000 else None
    return None


def cell_text(v: Any, limit: int = 120) -> str:
    if v is None:
        return ""
    t = re.sub(r"\s+", " ", str(v)).strip()
    return t[:limit]


def rows_from_sheet(ws: Any) -> List[Dict[str, Any]]:
    found = find_header(ws)
    if not found:
        return []
    header_row, mapping = found

    out: List[Dict[str, Any]] = []
    _last_school = None
    for row in ws.iter_rows(min_row=header_row + 1, values_only=True):
        # 合并单元格只有第一行有值，学校列向下填充
        if mapping.get("school") is not None and mapping["school"] < len(row):
            row = list(row)
            if _norm(row[mapping["school"]]):
                _last_school = row[mapping["school"]]
            elif _last_school:
                row[mapping["school"]] = _last_school
        out.extend(_row_to_position(row, mapping))
    return out


def parse_workbook(content: bytes) -> List[Dict[str, Any]]:
    """解析工作簿，返回所有 sheet 里识别到的岗位行。

    先试 openpyxl（xlsx），失败再试 xlrd（旧版 xls）。
    """
    out: List[Dict[str, Any]] = []

    try:
        wb = openpyxl.load_workbook(io.BytesIO(content), data_only=True, read_only=True)
        for ws in wb.worksheets:
            try:
                out.extend(rows_from_sheet(ws))
            except Exception:
                continue
        try:
            wb.close()
        except Exception:
            pass
        if out:
            return out
    except Exception:
        pass

    # 旧版 .xls（BIFF）走 xlrd
    try:
        import xlrd  # 延迟导入，没装也不影响 xlsx

        book = xlrd.open_workbook(file_contents=content)
        for sh in book.sheets():
            grid = [sh.row_values(r) for r in range(sh.nrows)]
            try:
                out.extend(rows_from_grid(grid))
            except Exception:
                continue
    except Exception:
        pass

    return out


def rows_from_grid(grid: List[List[Any]]) -> List[Dict[str, Any]]:
    """把二维数组当作 sheet 处理（给 xlrd / pdf 用）。"""
    best: Optional[Tuple[int, Dict[str, int]]] = None
    best_hits = 0
    for r_idx, row in enumerate(grid[:HEADER_SCAN_ROWS]):
        cells = [_norm(c) for c in row]
        if sum(len(c) for c in cells) < 8:
            continue
        if LIST_HEADER.search("".join(cells)):
            continue
        mapping = _map_header(cells)
        if len(mapping) > best_hits:
            best_hits = len(mapping)
            best = (r_idx, mapping)

    if not best or best_hits < MIN_HEADER_HITS:
        return []

    header_row, mapping = best
    # 多行表头合并（上一行写 招聘单位/拟聘人数，本行写 岗位名称/学历）
    if header_row >= 1:
        extra = _map_header([_norm(c) for c in grid[header_row - 1]])
        for k, v in extra.items():
            if k != "major_all" and k not in mapping:
                mapping[k] = v

    out: List[Dict[str, Any]] = []
    _last_school = None
    for row in grid[header_row + 1 :]:
        if mapping.get("school") is not None and mapping["school"] < len(row):
            row = list(row)
            if _norm(row[mapping["school"]]):
                _last_school = row[mapping["school"]]
            elif _last_school:
                row[mapping["school"]] = _last_school
        out.extend(_row_to_position(row, mapping))
    return out


def parse_pdf(content: bytes) -> List[Dict[str, Any]]:
    """解析 PDF 岗位表（深圳各区多用 PDF）：逐页抽表格，复用表头识别。"""
    try:
        import io

        import pdfplumber
    except Exception:
        return []

    out: List[Dict[str, Any]] = []
    try:
        with pdfplumber.open(io.BytesIO(content)) as pdf:
            for page in pdf.pages:
                try:
                    tables = page.extract_tables()
                except Exception:
                    continue
                for tbl in tables or []:
                    if not tbl or len(tbl) < 3:
                        continue
                    try:
                        out.extend(rows_from_grid(tbl))
                    except Exception:
                        continue
    except Exception:
        return []
    return out


def _row_to_position(row: Any, mapping: Dict[str, int]) -> List[Dict[str, Any]]:
    """单行 → 岗位。非教学岗位丢弃。"""
    if not row or all(c is None or str(c).strip() == "" for c in row):
        return []

    def get(field: str) -> Any:
        idx = mapping.get(field)
        if idx is None or idx >= len(row):
            return None
        return row[idx]

    headcount = parse_int(get("headcount"))
    subject_raw = cell_text(get("subject"), 60)
    post_name = cell_text(get("post_name"), 60)
    school = cell_text(get("school"), 60)
    duty = cell_text(get("duty"), 120)

    # 专业要求可能分列写在不同学历列里，合并去重
    major_cols = mapping.get("major_all") or ([] if "major" not in mapping else [mapping["major"]])
    parts: List[str] = []
    for ci in major_cols:  # type: ignore[union-attr]
        if isinstance(ci, int) and ci < len(row):
            t = cell_text(row[ci], 80)
            if t and t not in parts:
                parts.append(t)
    major_raw = " / ".join(parts)[:200]

    # 地区归一化：“湛江” → “湛江市”，才能和地区筛选对上
    region_raw = cell_text(get("region"), 30)
    region = subj.detect_region(region_raw, region_raw) if region_raw else ""

    if re.search(r"合计|总计|小计", post_name + school + subject_raw):
        return []

    subject = ""
    # 只从“学科列”和“岗位名称”取学科。
    # 绝不能从“专业要求”列反推：那是报考条件，不是招聘学科
    # （否则“要求心理学专业”的殡仪馆岗位会被当成招心理老师）。
    for src in (subject_raw, post_name, duty):
        if not src:
            continue
        hits = subj.detect_subjects(src)
        if hits:
            subject = hits[0]
            break

    # 中职专业岗位（如“中职工业机器人”）归入“中职专业课”
    if not subject and post_name.startswith("中职"):
        subject = "中职专业课"

    # 只保留教学岗。
    # 两种情形算教学岗：
    #   1) 岗位名称/职责里明确写“教师/教研/专任…”；
    #   2) 招聘单位是学校/教育机构，且职责描述是教学（省级大表常写“从事小学语文教学”）。
    # 但行政、教辅、实验、校医、财务等一律排除。
    ADMIN_POST = re.compile(
        r"行政|管理岗|管理人员|实验员|实验室|教辅|图书|财务|会计|校医|保健|后勤|工勤|"
        r"安保|保卫|宿管|秘书|干事|辅导员|科研|医生|护士|档案|教务员|总务"
    )
    is_teaching_name = bool(re.search(r"教师|教研|专任|任教|教练|教员", post_name)) \
        or bool(re.search(r"教学|任教|授课", duty))
    if ADMIN_POST.search(post_name) and not re.search(r"教师|任教", post_name):
        return []
    edu_school = bool(re.search(r"学校|幼儿园|中学|小学|学院|大学|教育局|教育研究院|少年宫", school))

    stage = ""
    stage_raw = cell_text(get("stage"), 40)
    if stage_raw:
        stage = subj.detect_stage(stage_raw)
    if not stage:
        stage = subj.detect_stage(post_name + " " + school + " " + subject_raw + " " + duty)

    # 职业教育专业岗（如“大数据技术教师”“模具设计与制造教师”）归入中职专业课
    if not subject and is_teaching_name and (
        stage in ("中职", "高校") or "职业" in school or "技师" in school or "开放大学" in school
    ):
        subject = "中职专业课"

    if not subject:
        return []

    if not is_teaching_name:
        # 学校单位 + 岗位名带学段学科（如“高中数学”）也算教学岗
        if not (edu_school and (re.search(r"教学|授课|任教|教师", post_name) or stage)):
            return []

    return [
        {
            "subject": subject,
            "stage": stage,
            "school": school,
            "region": region,
            "headcount": headcount,
            "education": cell_text(get("education"), 60),
            "major": major_raw,
            "age": cell_text(get("age"), 40),
            "cert": cell_text(get("cert"), 60),
            "note": cell_text(get("note"), 120),
            "post_name": post_name,
            "code": cell_text(get("code"), 30),
        }
    ]


def download(client: httpx.Client, url: str) -> Optional[bytes]:
    CACHE.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(url.encode()).hexdigest()[:24]
    cached = CACHE / (key + ".bin")
    if cached.exists() and cached.stat().st_size >= 512:
        return cached.read_bytes()
    try:
        r = client.get(url, timeout=60.0)
        if r.status_code != 200 or len(r.content) < 512:
            # 代理返回 502/空内容时，改为直连重试
            with httpx.Client(trust_env=False, timeout=60.0, follow_redirects=True,
                              headers=dict(client.headers)) as direct:
                r = direct.get(url)
        r.raise_for_status()
        data = r.content
        if len(data) < 512:
            return None
        cached.write_bytes(data)
        return data
    except Exception:
        return None


def process_attachment(client: httpx.Client, att: Dict[str, Any]) -> List[Dict[str, Any]]:
    """下载并解析单个附件。返回岗位行（已带 confidence）。"""
    ftype = att["ftype"]
    if ftype not in ("xlsx", "xls", "pdf"):
        return []
    # 非岗位表的附件不解析：专业对照表、参考目录、报名表、承诺书、联系方式…
    # 这些表里也有“专业/学科”字样，误当岗位表会产出学校/人数/学历全空的垃圾行。
    fname = att.get("filename") or ""
    if re.search(r"对照|参考目录|专业目录|报名表|承诺书|联系方式|问题解答|咨询|汇总|名单|目录|统计表|说明|清单|手册|授权书|材料", fname):
        return []
    data = download(client, att["url"])
    if not data:
        return []

    if ftype == "pdf":
        rows = parse_pdf(data)
    else:
        rows = parse_workbook(data)
    for r in rows:
        r["confidence"] = 0.85 if r["headcount"] else 0.6
    return rows


def apply_to_db(ann_id: int, rows: List[Dict[str, Any]]) -> int:
    """把附件解析出的岗位写入数据库（替换该公告的旧岗位）。"""
    if not rows:
        return 0
    with db.connect() as conn:
        conn.execute("DELETE FROM position WHERE announcement_id=?", (ann_id,))
        for r in rows:
            conn.execute(
                """INSERT INTO position (announcement_id, region, subject, stage, school, headcount,
                       education, major, age, cert, note, confidence)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    ann_id, r.get("region", ""), r["subject"], r["stage"], r["school"], r["headcount"],
                    r["education"], r["major"], r["age"], r["cert"],
                    (r.get("note") or "")
                    + ((" 岗位：" + r["post_name"]) if r.get("post_name") else "")
                    + (("（岗位编码 " + r["code"] + "）") if r.get("code") else ""),
                    r.get("confidence", 0.8),
                ),
            )
        conn.commit()
    return len(rows)
