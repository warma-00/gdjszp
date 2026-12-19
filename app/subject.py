# -*- coding: utf-8 -*-
"""学科 / 学段 / 地区 / 编制类型 归一化。"""
from __future__ import annotations

import pathlib
import re
from typing import Dict, List, Optional, Tuple

import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent
CONF = ROOT / "config" / "subjects.yaml"

_data = yaml.safe_load(CONF.read_text(encoding="utf-8"))

SUBJECTS: List[Tuple[str, List[str]]] = []
for _item in _data["subjects"]:
    SUBJECTS.append((_item["name"], [_item["name"]] + list(_item.get("aliases") or [])))

STAGES: List[Tuple[str, str]] = [(s["name"], s["pattern"]) for s in _data["stages"]]
REGIONS: List[str] = list(_data["regions"])
EST_INCLUDE: List[str] = list(_data["establishment"]["include"])
EST_EXCLUDE: List[str] = list(_data["establishment"]["exclude"])

SUBJECT_NAMES: List[str] = [n for n, _ in SUBJECTS]
STAGE_NAMES: List[str] = [n for n, _ in STAGES]
# 踩过的坑：把“专业”“招聘”“学科”算作语境，导致
#   “专业技术人员” → 误判成中职专业课
#   “农业科学/材料科学进入ESI前1%” → 误判成科学/化学/数学/历史
# 所以语境词只保留强信号。
SUBJ_CONTEXT = re.compile(r"教师|任教|专任|授课|招聘岗位|岗位表|兼教|教学岗")

# 学校实力介绍、学科排名类句子，一律跳过
NOISE_SENTENCE = re.compile(
    r"学科建设|学科排名|一流学科|重点学科|学科门类|学科进入|ESI|排名前|世界一流|优势学科|学科评估|学位授权"
)

# 泛岗位：即使句子里有学科词，也不是“某学科教师岗”
GENERIC_POST = re.compile(
    r"专业技术人员|工作人员|行政人员|管理人员|工勤|辅系列|实验员|辅导员|教务员|保健员|财务|会计"
)

NOISE_PHRASES = [
    "政治素质",
    "思想政治素质",
    "政治立场",
    "政治面貌",
    "政治方向",
    "政治理论",
    "思想政治工作",
    "历史沿革",
    "地理位置",
    "物理条件",
    "化学物质",
]


def context_text(text: str) -> str:
    """只保留带招聘语境的句子，并剔除常见歧义短语。"""
    if not text:
        return ""
    segs = [s for s in re.split(r"[。；;\n]", text) if s and is_subject_position(s)]
    scope = "\n".join(segs)
    for noise in NOISE_PHRASES:
        scope = scope.replace(noise, "")
    return scope


def is_subject_position(sentence: str) -> bool:
    """判断一句话是否在讲“某学科的教师岗位”。"""
    if not sentence:
        return False
    if NOISE_SENTENCE.search(sentence):
        return False
    if not SUBJ_CONTEXT.search(sentence):
        return False
    if GENERIC_POST.search(sentence) and not re.search(r"教师|任教", sentence):
        return False
    return True


def detect_subjects_in_context(text: str) -> List[str]:
    return detect_subjects(context_text(text))


def detect_subjects(text: str) -> List[str]:
    """返回文本中出现的学科（去重、按词典顺序）。长别名优先，避免子串误判。"""
    if not text:
        return []
    found: List[str] = []
    for name, aliases in SUBJECTS:
        # 长别名先匹配，命中后把命中片段挖掉，减少"小学语文"被"语文"重复计算
        for alias in sorted(aliases, key=len, reverse=True):
            if alias and alias in text:
                found.append(name)
                break
    return found


def detect_stage(text: str) -> str:
    if not text:
        return ""
    for name, pattern in STAGES:
        if re.search(pattern, text):
            return name
    return ""


def detect_region(text: str, default: str = "") -> str:
    if not text:
        return default
    for r in REGIONS:
        # "广州市" 与 "广州" 都算
        if r in text or r[:-1] in text:
            return r
    return default


def detect_establishment(text: str) -> Optional[int]:
    """1=编制内, 0=非编制, None=未提及"""
    if not text:
        return None
    hit_ex = [k for k in EST_EXCLUDE if k in text]
    hit_in = [k for k in EST_INCLUDE if k in text]
    if hit_ex and not hit_in:
        return 0
    if hit_in and not hit_ex:
        return 1
    if hit_in and hit_ex:
        # 都出现时，看谁先出现（公告主体通常先声明性质）
        pos_in = min(text.find(k) for k in hit_in)
        pos_ex = min(text.find(k) for k in hit_ex)
        return 1 if pos_in < pos_ex else 0
    return None


def subject_stats() -> Dict[str, int]:
    return {n: 0 for n in SUBJECT_NAMES}


# “语文30人”“数学 25 名”这种分学科人数写法
SUBJ_COUNT = re.compile(r"([\u4e00-\u9fa5]{2,6})\s*(\d{1,4})\s*(?:名|人)")


def extract_subject_counts(text: str) -> Dict[str, int]:
    """从一段文字里抽“学科→人数”。只认词典里的学科，其余忽略。"""
    out: Dict[str, int] = {}
    if not text:
        return out
    for m in SUBJ_COUNT.finditer(text):
        word, num = m.group(1), int(m.group(2))
        hits = detect_subjects(word)
        if not hits or len(hits) > 1:
            continue
        if 0 < num < 10000:
            out[hits[0]] = out.get(hits[0], 0) + num
    return out
