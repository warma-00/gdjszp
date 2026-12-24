# -*- coding: utf-8 -*-
"""公告解析层：标题 / 正文 / 附件 / 时间节点 / 招聘人数 / 条件字段。

设计原则：
1. 规则优先（可解释、可调试），抽不出来的字段留空并降 confidence，绝不瞎猜；
2. 所有结果都标注置信度，前端提示"以官方原文为准"；
3. 附件表格解析（P2）在此扩展，接口先留好。
"""
from __future__ import annotations

import hashlib
import re
from datetime import date as _date
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin

from bs4 import BeautifulSoup

DATE_RE = re.compile(r"(20\d{2})\s*[年\-/.．]\s*(\d{1,2})\s*[月\-/.．]\s*(\d{1,2})")
ATTACH_RE = re.compile(r"\.(xlsx?|docx?|pdf|zip|rar|wps|et|txt|csv)(?:\?|$)", re.I)

# ---- 时间节点关键词（顺序敏感：先具体后笼统） ----
EVENT_KINDS: List[Tuple[str, str]] = [
    ("笔试确认", r"笔试确认"),
    ("准考证", r"准考证"),
    ("资格复审", r"资格复审|资格审查|资格审核|现场审核"),
    ("笔试", r"笔试"),
    ("面试", r"面试"),
    ("报名", r"报名"),
    ("体检", r"体检"),
    ("成绩", r"成绩公布|成绩查询|公布成绩"),
]

# 这些句子里的日期不是考试安排，不能当时间节点：
#   “最后取得教师资格证时间为2027年8月31日前”
#   “须于2027年6月30日前取得毕业证书、学位证书”
#   “递补人选…体检、考察、公示规定”
EVENT_NOISE = re.compile(
    r"取得.{0,14}(资格证|毕业证|学位证|证书)|教师资格笔试|认证函|最迟可于|承诺|未能取得|"
    r"应届毕业生.{0,20}取得|须出具|可先报名|须于.{0,16}提供|递补|公示规定|"
    r"报名截止前取得|可于.{0,12}前提供"
)

# 先看“带明确时间词”的复合写法，再看单个关键词。
# 解决：“笔试时间安排在12月26日…具体见准考证”被当成准考证；
#        “笔试成绩公布”被当成笔试；“确认是否参加笔试”被当成笔试。
KIND_RULES_ORDERED: List[Tuple[str, str]] = [
    ("笔试确认", r"笔试确认|确认是否参加笔试|参加笔试确认|笔试线上确认"),
    ("准考证", r"(打印|领取|下载|发放).{0,8}准考证|准考证.{0,6}(打印|领取|下载)"),
    ("成绩", r"笔试成绩|面试成绩|成绩公布|成绩查询|公布.{0,6}成绩|成绩核查"),
    ("笔试", r"笔试时间|笔试安排|笔试定于|笔试计划|笔试将于|笔试暂定"),
    ("面试", r"面试时间|面试安排|面试定于|面试将于|面试计划|面试暂定"),
    ("报名", r"报名时间|报名起止|报名日期|报名截止"),
    ("资格复审", r"资格复审|资格审查|资格审核|现场审核"),
    ("体检", r"体检时间|体检安排|体检定于"),
]

EDU_TOKEN = re.compile(
    r"(博士研究生|硕士研究生|研究生|本科及以上|本科|大专及以上|专科及以上|大专|专科|中专|高中及以上)"
)
AGE_RE = re.compile(r"(\d{2})\s*(?:周岁|岁)\s*(?:及)?以下")
MAJOR_RE = re.compile(r"(?:专业要求|所学专业|专业名称)[:：]?\s*([^。；\n]{2,80})")
HEADCOUNT_PATTERNS = [
    # “公开招聘中小学教师120名”这类中间夹限定语的写法
    re.compile(r"招聘[^\d。；，,\n]{0,16}?(\d+)\s*(?:名|人)"),
    re.compile(r"招聘人数\s*[:：]?\s*(\d+)"),
    re.compile(r"(\d+)\s*个\s*(?:岗位|职位)"),
    re.compile(r"计划(?:招聘|招录)[^\d。；\n]{0,12}?(\d+)"),
]
REQ_HINT = re.compile(r"(?:条件|要求|资格)")


def decode(content: bytes, headers: Any) -> str:
    """政务站编码五花八门，按 header charset → utf-8 → gb18030 依次尝试。"""
    encs: List[str] = []
    try:
        ct = headers.get("content-type", "") or ""
        m = re.search(r"charset=([\w\-]+)", ct, re.I)
        if m:
            encs.append(m.group(1).lower())
    except Exception:
        pass
    encs += ["utf-8", "gb18030"]
    for enc in encs:
        try:
            return content.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return content.decode("utf-8", "ignore")


def to_soup(html: str) -> BeautifulSoup:
    try:
        return BeautifulSoup(html, "lxml")
    except Exception:
        return BeautifulSoup(html, "html.parser")


def norm_date(match: Tuple[str, str, str]) -> str:
    y, mo, d = (int(x) for x in match)
    return "%04d-%02d-%02d" % (y, mo, d)


CAND_SELECTORS = [
    ".article_con",
    ".article-content",
    ".article",
    "#zoom",
    ".TRS_Editor",
    ".art_con",
    ".con_txt",
    ".news-content",
    "div.content",
    "div.detail",
    "div.view",
    "article",
]

BAD_CLASS = re.compile(
    r"footer|nav|header|crumbs|breadcrumb|sidebar|share|comment|related|copyright|friendlink",
    re.I,
)


def _is_noise(tag: Any) -> bool:
    """判断容器是否属于页脚/导航/侧栏这类噪音区。"""
    chain = [tag] + list(tag.parents)
    for node in chain:
        if getattr(node, "name", None) in ("footer", "nav", "header", "aside"):
            return True
        cls = " ".join(node.get("class") or []) + " " + (node.get("id") or "")
        if cls.strip() and BAD_CLASS.search(cls):
            return True
    return False


def main_block(soup: BeautifulSoup) -> Any:
    """找正文容器。

    先试政务站常见的正文选择器，命中且内容够长就锁定；否则退回到
    "排除页脚/导航后文字最多的容器"。
    """
    best = None
    best_len = 0

    for sel in CAND_SELECTORS:
        for node in soup.select(sel):
            if _is_noise(node):
                continue
            length = len(node.get_text(strip=True))
            if length > best_len:
                best, best_len = node, length
        if best is not None and best_len > 300:
            break

    if best is None:
        for node in soup.find_all(["div", "section", "article", "td"]):
            if _is_noise(node):
                continue
            length = len(node.get_text(strip=True))
            if length > best_len:
                best, best_len = node, length

    if best is None:
        best = soup.body or soup
    return best


def body_text(soup: BeautifulSoup) -> str:
    return main_block(soup).get_text("\n", strip=True)


def body_html(soup: BeautifulSoup) -> str:
    blk = main_block(soup)
    # 去掉脚本样式，保留表格结构（岗位表常内嵌在正文里）
    for bad in blk.find_all(["script", "style"]):
        bad.decompose()
    return str(blk)


# 页面装饰性文字，转载站会在标题后面拼这些，必须剔掉
TITLE_JUNK = re.compile(
    r"(进入阅读模式|阅读模式|点击查看|查看详情|详情请点|原文阅读|"
    r"_广东中公教育|_中公教育网|_华图教育|_粉笔|-广东人事考试网)\s*$"
)


def clean_title(title: str) -> str:
    t = title or ""
    # 反复剥，因为可能叠了好几层后缀
    for _ in range(3):
        new = TITLE_JUNK.sub("", t).strip()
        if new == t:
            break
        t = new
    return re.sub(r"\s+", " ", t).strip()


def page_title(soup: BeautifulSoup) -> str:
    blk = main_block(soup)
    for sel in ("h1", "h2.title", ".title", ".article-title", ".art_title"):
        node = blk.select_one(sel) if hasattr(blk, "select_one") else None
        if node:
            t = node.get_text(" ", strip=True)
            if len(t) >= 8:
                return t
    if soup.title:
        t = soup.title.get_text(" ", strip=True)
        t = re.split(r"[_\-\|｜]", t)[0].strip()
        return t
    return ""


def find_attachments(soup: BeautifulSoup, base_url: str) -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = []
    seen = set()
    for a in soup.find_all("a", href=True):
        href = a["href"]
        path = href.split("?")[0]
        if not ATTACH_RE.search(path):
            continue
        url = urljoin(base_url, href)
        if url in seen:
            continue
        seen.add(url)
        name = a.get_text(" ", strip=True) or path.rsplit("/", 1)[-1]
        out.append(
            {
                "url": url,
                "filename": name[:120],
                "ftype": path.rsplit(".", 1)[-1].lower(),
            }
        )
    return out


def segments(text: str) -> List[str]:
    return [s.strip() for s in re.split(r"[。；;\n\r]", text) if s.strip()]


def events_from_title(title: str, fallback_year: int = 0) -> List[Dict[str, Any]]:
    """从标题里抽报名时间。

    考编资讯网站的标题写法很固定：
      “惠州市教育局招聘市直公办中小学（幼儿园）教师270人，报名时间：12月7-13日”
    这种写法比正文更好用，因为正文常常只写“详见公告”。
    """
    if not title:
        return []
    year = fallback_year or _date.today().year

    out: List[Dict[str, Any]] = []
    seen = set()

    # 报名时间：12月8-14日 / 12月8日至14日 / 12月8日-12月14日
    pats = [
        re.compile(r"报名时间[:：]?\s*(\d{1,2})\s*月\s*(\d{1,2})\s*[-—~至到]\s*(\d{1,2})\s*日"),
        re.compile(r"报名时间[:：]?\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日\s*[-—~至到]\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日"),
    ]
    for i, pat in enumerate(pats):
        for m in pat.finditer(title):
            try:
                if i == 0:
                    mo, d1, d2 = int(m.group(1)), int(m.group(2)), int(m.group(3))
                    mo2 = mo
                else:
                    mo, d1, mo2, d2 = (int(m.group(k)) for k in (1, 2, 3, 4))
                start = "%04d-%02d-%02d" % (year, mo, d1)
                end = "%04d-%02d-%02d" % (year, mo2, d2)
            except ValueError:
                continue
            if start in seen:
                continue
            seen.add(start)
            out.append(
                {
                    "kind": "报名",
                    "start_date": start,
                    "end_date": end,
                    "place": "",
                    "note": m.group(0),
                }
            )
    return out


def extract_events(text: str) -> List[Dict[str, Any]]:
    """从句子级切片里找 报名/笔试/面试 的时间地点。"""
    events: List[Dict[str, Any]] = []
    seen = set()
    segs = segments(text)
    for i, seg in enumerate(segs):
        if len(seg) > 260:
            continue
        dates = DATE_RE.findall(seg)
        if not dates:
            # 小标题单独成行（如 “1.报名时间”），日期在下一行 → 拼起来再判
            if len(seg) <= 20 and i + 1 < len(segs):
                nxt = segs[i + 1]
                if len(nxt) <= 80 and DATE_RE.search(nxt):
                    seg = seg + " " + nxt
                    dates = DATE_RE.findall(seg)
            if not dates:
                continue
        # 跳过与考试安排无关的日期句（取得资格证、毕业证、递补等）
        if EVENT_NOISE.search(seg):
            continue
        # 事件类型：先看带明确时间词的复合写法，再退回“最早出现的关键词”
        kind = ""
        for k, pat in KIND_RULES_ORDERED:
            if re.search(pat, seg):
                kind = k
                break
        if not kind:
            best_kind, best_pos = "", 10 ** 9
            for k, pat in EVENT_KINDS:
                m = re.search(pat, seg)
                if m and m.start() < best_pos:
                    best_kind, best_pos = k, m.start()
            kind = best_kind
        if not kind:
            continue
        start = norm_date(dates[0])
        end = norm_date(dates[1]) if len(dates) > 1 else None
        place = ""
        m = re.search(r"(?:地点|地址|考点|考场)[:：]?\s*([^，。；\n]{2,50})", seg)
        if m:
            place = m.group(1).strip()
        key = (kind, start)
        if key in seen:
            continue
        seen.add(key)
        events.append(
            {
                "kind": kind,
                "start_date": start,
                "end_date": end,
                "place": place,
                "note": seg[:120],
            }
        )
    # 报名/笔试/面试 优先级排序
    order = {k: i for i, (k, _) in enumerate(EVENT_KINDS)}
    events.sort(key=lambda e: (e["start_date"], order.get(e["kind"], 99)))
    return events


def extract_headcount(text: str) -> Optional[int]:
    for pat in HEADCOUNT_PATTERNS:
        m = pat.search(text)
        if m:
            try:
                n = int(m.group(1))
            except ValueError:
                continue
            if 0 < n < 100000:
                return n
    return None


def extract_requirements(text: str) -> Dict[str, str]:
    edu_hits = EDU_TOKEN.findall(text)
    education = edu_hits[0] if edu_hits else ""

    age = ""
    m = AGE_RE.search(text)
    if m:
        age = "%s周岁以下" % m.group(1)

    major = ""
    m = MAJOR_RE.search(text)
    if m:
        major = m.group(1).strip()[:60]

    cert = ""
    if "教师资格" in text:
        cert = "需教师资格证"

    return {"education": education, "age": age, "major": major, "cert": cert}


# 公告类型：只看标题。政务站标题写法极固定，用标题判定最稳。
# 顺序敏感：先排除“不是新招聘”的类型。
TYPE_RULES: List[Tuple[str, str]] = [
    ("更正/补充", r"更正|补充公告|延期|推迟|取消岗位|岗位调整|变更公告|补充说明"),
    ("拟聘公示", r"拟聘|拟录用|拟选调|录用公示|拟聘用|拟任|入围名单|录用人员|公示"),
    ("准考证", r"准考证"),
    ("体检/考察", r"体检|考察"),
    ("成绩/分数线", r"成绩|分数线|合格线|最低控制线"),
    ("面试/复审", r"面试|资格复审|资格审查|资格审核|递补"),
]

# 噪音：比赛、评选、课题、培训、会议…这些不是招聘公告，直接丢弃。
# 用户明确要求：“把什么比赛的信息都抓取来了” —— 这里彻底过滤。
NOISE_TITLE = re.compile(
    r"比赛|竞赛|大赛|获奖|获奖名单|评选|评审|征文|征集|立项|结题|课题|项目申报|"
    r"培训|研修|研讨|论坛|会议|座谈|观摩|展示活动|成果展示|教学展示|"
    r"表彰|奖励|表扬|先进|优秀案例|典型案例|示范校|特色校|"
    r"招生|中考|高考|学业水平|考试报名|报名通知|温馨提示|温馨提示|"
    r"关于印发|工作要点|年度计划|工作报表|预算|决算|采买|招标|中标|"
    r"研讨会|交流会|推进会|部署会|调度会|经验交流|总结会|"
    r"安全检查|督查|视导|调研|巡视|廉政|党建|主题教育|"
    # 备考/题库类内容（中公等资讯站会发，不是招聘公告）
    r"每日一练|知识点|怎么考|备考|题库|试题|模拟题|历年|真题|"
    r"网课|直播|讲座|公开课|课程|图书|教材|大纲解读|报考指导|报名入口|成绩查询"
)

# “新招聘”必须同时满足：含招聘动作词 + 不含排除词
RECRUIT_ACT = re.compile(r"招聘|选聘|招录|公开选调|人才引进|招考|诚聘|引进")
RECRUIT_EXCL = re.compile(
    r"公示|结果|名单|印发|方案|报表|工作计划|通知|提示|指南|解读|办法|规定|标准|大纲|简章说明"
)

# 与教师无关的单位/岗位（医院、运动队等），即使正文提到“教师”也排除
NON_TEACHER_UNIT = re.compile(
    r"医院|卫生院|保健院|疾控|血站|研究所|研究院|剧院|演艺|运动员|球队|体工队|疗养院"
)
TEACHER_KW = re.compile(r"教师|教职员|专任教师|师资|教研员|园长|校长|辅导员|教学人员")
EDU_UNIT = re.compile(r"学校|中学|小学|幼儿园|学院|大学|教育局|教育厅|教育体育局|教育研究院|少年宫")


def classify(title: str, text_head: str = "") -> str:
    t = title or ""
    if NOISE_TITLE.search(t):
        return "其他"
    for name, pat in TYPE_RULES:
        if re.search(pat, t):
            return name
    if RECRUIT_ACT.search(t) and not RECRUIT_EXCL.search(t):
        return "招聘公告"
    return "其他"


# 非教师岗位：医院、卫生、农信、海关、金融、国企…这些即使带“招聘”也不收
NON_TEACHER_POST = re.compile(
    r"医院|卫生|医疗|卫健|疾控|血站|保健院|护理|"
    r"农信|农商|银行|金融|保险|证券|"
    r"海关|税务|公安|监狱|消防|城管|气象|"
    r"国企|集团公司|有限公司|股份公司|央企|"
    r"机关事业单位|机关单位|编外人员|"
    r"急需紧缺人才|高层次人才引进|"
    r"合同制管理助理|非教学岗|管理助理|行政助理"
)

# 严格筛除：不是教师岗的招聘，一律不要。
# 用户明确要求：“只需要教师岗位，博士后、行政等务必筛除”。
NOT_TEACHER_RECRUIT = re.compile(
    r"博士后|"
    r"博士研究生|博士招聘|招聘博士|博士人才|青年博士|优秀博士|"
    r"辅导员|"
    r"行政|管理岗|管理人员|行政人员|综合管理|管理人员|"
    r"专业技术人员|技术人员|"
    r"高层次人才|学科带头人|学科骨干|学术骨干|领军人才|拔尖人才|优秀人才|青年人才|"
    r"人才引进|人才招聘|紧缺人才|"
    r"教辅|实验员|实验室|实验技术|"
    r"校医|保健员|保健医生|护士|护理|"
    r"财务|会计|审计|"
    r"图书|档案|"
    r"后勤|工勤|安保|保卫|宿管|食堂|"
    r"校编工作人员|C类岗位|临聘人员|合同工|助理|"
    r"康复|教研员|"
    r"科研助理|项目助理|教务员"
)

# 教育类单位：只要命中，就不该被 NON_TEACHER_POST 误伤
# （例：“广东食品药品职业学院”含“药品”，但它是学校，招的是教师）
EDU_STRONG = re.compile(
    r"学校|中学|小学|幼儿园|学院|大学|教育局|教育厅|教育体育局|教育研究院|少年宫"
)

# 广东相关词（标题里出现任意一个就算广东）
GD_HINTS = re.compile(
    r"广东|广州|深圳|珠海|汕头|佛山|韶关|湛江|肇庆|江门|茂名|惠州|梅州|汕尾|河源|阳江|清远|东莞|中山|潮州|揭阳|云浮|粤"
)
# 其他省份（转载站是全国站，会混进外省公告）
OTHER_PROV = re.compile(
    r"山东|北京|上海|天津|重庆|河北|山西|辽宁|吉林|黑龙江|江苏|浙江|安徽|福建|江西|"
    r"河南|湖北|湖南|广西|海南|四川|贵州|云南|陕西|甘肃|青海|宁夏|新疆|西藏|内蒙古"
)


def is_guangdong(title: str) -> bool:
    """标题是不是广东的公告。外省公告（如山东）返回 False。"""
    t = title or ""
    if GD_HINTS.search(t):
        return True
    if OTHER_PROV.search(t):
        return False
    return True


def is_teacher_related(title: str, body_head: str = "") -> bool:
    t = title or ""
    # 公务员/选调生不是教师岗
    if re.search(r"公务员|选调生", t) and not re.search(r"教师", t):
        return False

    # 助理/职员/合同制人员 不是教师岗（即使带“教师”二字）
    if re.search(r"教师助理|实践教师助理|教学助理|助教|职员|合同制人员|聘用制人员", t):
        return False

    if NOT_TEACHER_RECRUIT.search(t) and not re.search(r"教师|教职员|教职工", t):
        return False
    if re.search(r"教师|教职员|教职工|师资", t):
        return True

    # 教育类单位（学校/学院/教育局）优先，但不包括非教学岗
    if EDU_STRONG.search(t):
        if NOT_TEACHER_RECRUIT.search(t):
            return False
        if re.search(r"非教学岗|管理助理|行政助理|编外|勤杂|工勤|实验员|教务员", t):
            return False
        # 医院附属、医疗卫生类不算
        if re.search(r"医院|卫生|医疗|卫健", t):
            return False
        # 高校“招聘工作人员/专业技术人员”这类未写明教师的，不当作教师公告
        if re.search(r"工作人员|专业技术人员|行政|管理", t) and not re.search(r"教师|教职员", t):
            return False
        # 高校/学院只招“工作人员/高层次人才”而未提教师的，不算
        if re.search(r"学院|大学", t) and not re.search(
            r"教师|教职员|教职工|教育系统|学校|中学|小学|幼儿园|辅导员", t
        ):
            return False
        return True

    if NON_TEACHER_UNIT.search(t):
        return False
    if NON_TEACHER_POST.search(t):
        return False

    head = (body_head or "")[:1200]
    return bool(re.search(r"教师岗位|专任教师|教职员|招聘教师|教师招聘", head))


def meta_map(soup: BeautifulSoup) -> Dict[str, str]:
    """广东政务站普遍带 ArticleTitle / PubDate / ContentSource 元数据，最可靠。"""
    out: Dict[str, str] = {}
    for m in soup.find_all("meta"):
        name = (m.get("name") or m.get("property") or "").strip()
        if not name:
            continue
        out[name.lower()] = (m.get("content") or "").strip()
    return out


def guess_unit(soup: BeautifulSoup, title: str) -> str:
    """从标题前缀猜发布单位，如"广州市教育局关于…" -> 广州市教育局"""
    m = re.match(r"^([\u4e00-\u9fa5]{2,20}?(?:局|厅|委员会|办公室|人民政府|学校|学院|大学|中心))", title)
    if m:
        return m.group(1)
    node = soup.select_one(".source, .unit, .fbsj, .author")
    if node:
        t = node.get_text(" ", strip=True)
        if t and len(t) < 30:
            return t
    return ""


def hash_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "ignore")).hexdigest()[:32]


def parse_detail(html: str, url: str, source_region: str = "") -> Dict[str, Any]:
    soup = to_soup(html)
    meta = meta_map(soup)

    title = meta.get("articletitle") or meta.get("og:title") or page_title(soup)
    site = meta.get("sitename") or ""
    if site and title.endswith(site):
        title = title[: -len(site)].strip()
    title = clean_title(re.sub(r"\s+", " ", title).strip())

    text = body_text(soup)
    head = "\n".join(segments(text)[:40])  # 前置声明区，用于判断编制性质

    published = ""
    pub_meta = meta.get("pubdate") or meta.get("publishdate") or ""
    m = DATE_RE.search(pub_meta) if pub_meta else None
    if not m:
        m = DATE_RE.search(text[:600])
    if m:
        published = norm_date(m.groups())

    unit = guess_unit(soup, title) or meta.get("contentsource", "")
    if re.fullmatch(r"本网|本站|转载|原创|佚名|未知|来源", unit or ""):
        unit = ""

    # 标题里常常写着报名时间（考编资讯站尤其如此），优先用它
    year = 0
    if published:
        try:
            year = int(published[:4])
        except ValueError:
            year = 0
    title_events = events_from_title(title, year)
    body_events = extract_events(text)
    # 标题里已经明确的报名时间，不再被正文里的模糊句子覆盖
    kinds_in_title = {(e["kind"], e["start_date"]) for e in title_events}
    events = title_events + [
        e for e in body_events if (e["kind"], e["start_date"]) not in kinds_in_title
    ]

    return {
        "url": url,
        "title": title,
        "unit": unit,
        "column": meta.get("columnname", ""),
        "published_at": published,
        "category": classify(title, text),
        "body": text,
        "body_html": body_html(soup),
        "body_hash": hash_text(text),
        "attachments": find_attachments(soup, url),
        "events": events,
        "headcount_title": extract_headcount(title),
        "headcount_body": extract_headcount(text),
        "headcount": extract_headcount(title) or extract_headcount(text),
        "requirements": extract_requirements(text),
        "head_text": head,
        "source_region": source_region,
    }
