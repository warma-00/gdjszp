# -*- coding: utf-8 -*-
"""把网站导出成纯静态文件（dist/），用于 GitHub Pages 等免费静态托管。

用法：
    uv run python -m app.export_static
输出：
    dist/index.html            首页（内嵌全部岗位数据，前端 JS 筛选）
    dist/position/{id}.html    岗位详情
    dist/announcement/{id}.html 公告详情
    dist/announcements.html    招聘公告列表
    dist/calendar.html         考试日历
    dist/static/style.css      样式
"""
from __future__ import annotations

import json
import pathlib
import re
import shutil
import warnings
from typing import Any, Dict, List

warnings.filterwarnings("ignore")

from fastapi.testclient import TestClient  # noqa: E402

from . import db  # noqa: E402
from .main import app, query_positions, subject_summary, MIN_PUBLISHED  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parent.parent
DIST = ROOT / "dist"

# 静态站不导出的页面（仅本机使用）
DROP_NAV = re.compile(r'<a href="/?(ingest|sources)"[^>]*>[^<]*</a>')


def fix_html(html: str, in_subdir: bool) -> str:
    """把绝对链接改写成静态站可用的相对链接。"""
    html = DROP_NAV.sub("", html)
    prefix = "../" if in_subdir else ""
    html = html.replace('href="/', 'href="' + prefix)
    html = html.replace('action="/', 'action="' + prefix)
    html = html.replace('src="/', 'src="' + prefix)
    # /position/123 -> position/123.html
    html = re.sub(r'href="((?:\.\./)?)position/(\d+)', r'href="\1position/\2.html', html)
    html = re.sub(r'href="((?:\.\./)?)announcement/(\d+)', r'href="\1announcement/\2.html', html)
    html = html.replace('href="' + prefix + '"', 'href="' + prefix + 'index.html"')
    html = html.replace('href="' + prefix + 'announcements"', 'href="' + prefix + 'announcements.html"')
    html = html.replace('href="' + prefix + 'calendar"', 'href="' + prefix + 'calendar.html"')
    html = html.replace('href="' + prefix + 'positions"', 'href="' + prefix + 'index.html"')
    return html


def build_index_data() -> List[Dict[str, Any]]:
    rows = query_positions(doc_type="招聘公告", limit=5000)
    out = []
    for r in rows:
        out.append(
            {
                "id": r["id"],
                "s": r["subject"] or "",
                "st": r["stage"] or "",
                "sch": r["school"] or r["unit"] or r["title"] or "",
                "hc": r["headcount"],
                "rg": r["region"] or "",
                "edu": r["education"] or "",
                "mj": (r["major"] or "")[:60],
                "ae": r["apply_end"] or "",
                "est": r["is_establishment"],
                "src": r["source_id"] or "",
                "t": r["title"] or "",
                "u": r["url"] or "",
                "n": r["note"] or "",
            }
        )
    return out


INDEX_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#5c7d70">
<title>广东教师招聘 · 岗位速查</title>
<link rel="stylesheet" href="static/style.css">
</head>
<body>
<div class="app">
  <header class="hero">
    <div class="hero-inner">
      <h1><span class="logo">粤</span>广东教师招聘 · 岗位速查</h1>
      <p>按学科、城市、学段筛选教师岗位，点开卡片查看详情。收录广东全省中小学、幼儿园、中职及高校的<strong>教师岗位</strong>（全学科），博士后、辅导员、行政教辅已全部筛除。只展示 2026 年下半年起的公告，已截止岗位仅作留存查阅，报名以原始公告为准。</p>
      <div class="hero-pill">岗位 __TOTAL__ · 公告 __ANNS__</div>
      <nav class="hero-nav">
        <a href="index.html" class="on">岗位</a>
        <a href="announcements.html">公告</a>
        <a href="calendar.html">日历</a>
      </nav>
    </div>
  </header>

  <div class="theme-bar" aria-label="切换配色">
    <span class="tb-label">配色</span>
    <button type="button" class="tdot" data-theme="green" title="雾绿"></button>
    <button type="button" class="tdot" data-theme="blue" title="雾蓝"></button>
    <button type="button" class="tdot" data-theme="violet" title="藕紫"></button>
    <button type="button" class="tdot" data-theme="orange" title="陶土"></button>
    <button type="button" class="tdot" data-theme="rose" title="豆沙"></button>
    <button type="button" class="tdot" data-theme="slate" title="燕麦"></button>
  </div>

  <main class="container">
    <div class="card">
      <h2 class="card-title">筛选条件</h2>
      <input class="search" type="text" id="q" placeholder="搜索单位 / 专业 / 岗位关键词">
      <div class="field-label">学科方向</div>
      <div class="chips" id="subjChips"></div>
      <div class="subj-counts" id="subjCounts"></div>
      <div class="filters-grid">
        <div>
          <div class="field-label">城市</div>
          <select class="select" id="region"><option value="">全部城市</option></select>
        </div>
        <div>
          <div class="field-label">学段</div>
          <select class="select" id="stage"><option value="">全部学段</option></select>
        </div>
        <div>
          <div class="field-label">编制属性</div>
          <select class="select" id="est">
            <option value="">全部属性</option>
            <option value="1">事业编制</option>
            <option value="0">非编 / 合同制</option>
          </select>
        </div>
        <div>
          <div class="field-label">状态</div>
          <select class="select" id="status">
            <option value="">全部状态（默认）</option>
            <option value="open">在招（可报名）</option>
            <option value="closed">已截止</option>
          </select>
        </div>
      </div>
      <div class="btn-row">
        <button class="btn-reset" type="button" id="applyBtn">应用筛选</button>
        <button class="btn-reset" type="button" id="resetBtn">重置筛选</button>
      </div>
    </div>

    <div class="result-line" id="resultLine"></div>
    <div class="job-list" id="list"></div>
    <div class="pager" id="pager"></div>
    <div id="openBlock">__OPEN_BLOCK__</div>
  </main>

  <footer class="footer">
    数据来自广东省人社厅及各市教育局公开发布的招聘公告，机器自动抽取，<strong>可能存在误差，请以官方原文为准</strong>。<br>
    每隔一天更新一次 · 仅用于个人备考信息汇总
  </footer>
</div>

<script id="data" type="application/json">__DATA__</script>
__EXTRA_CHUNKS__
<script>
(function(){
  // 数据分片合并：先取内嵌的第一片，再合并后台加载的各片
  var DATA = (window.GDJSZP_DATA || []).slice();
  DATA = DATA.concat(JSON.parse(document.getElementById('data').textContent)).filter(function(r){ return r.s; });
  var PER = 30, page = 1, filtered = DATA;
  var $ = function(id){ return document.getElementById(id); };

  function todayStr(){ var d=new Date(); return d.getFullYear()+'-'+String(d.getMonth()+1).padStart(2,'0')+'-'+String(d.getDate()).padStart(2,'0'); }
  function daysLeft(s){ if(!s) return null; var t=new Date(s+'T00:00:00'), n=new Date(todayStr()+'T00:00:00'); return Math.round((t-n)/86400000); }

  // 学科选项
  var subjects = [], counts = {};
  DATA.forEach(function(r){ if(!counts[r.s]){ counts[r.s]=0; subjects.push(r.s);} counts[r.s]+=(r.hc||0); });
  subjects.sort(function(a,b){ return counts[b]-counts[a]; });

  var curSubject = '';
  function renderChips(){
    var h = '<a class="chip-btn ' + (curSubject===''?'on':'') + '" data-s="">全部</a>';
    subjects.forEach(function(s){
      h += '<a class="chip-btn ' + (curSubject===s?'on':'') + '" data-s="'+esc(s)+'">'+esc(s)+'</a>';
    });
    $('subjChips').innerHTML = h;
    $('subjChips').querySelectorAll('.chip-btn').forEach(function(a){
      a.addEventListener('click', function(){ curSubject = a.getAttribute('data-s'); renderChips(); apply(); });
    });
    var c = '<span class="sc-label">各科人数</span>';
    subjects.forEach(function(s){ c += '<span class="sc">'+esc(s)+'<b>'+counts[s]+'</b></span>'; });
    $('subjCounts').innerHTML = curSubject ? '' : c;
    $('subjCounts').style.display = curSubject ? 'none' : '';
  }

  // 城市 / 学段下拉（广东省不是城市，不放进城市选项）
  var regions = {}, stages = {};
  DATA.forEach(function(r){ if(r.rg && r.rg !== '广东省') regions[r.rg]=1; if(r.st) stages[r.st]=1; });
  Object.keys(regions).sort().forEach(function(x){ $('region').insertAdjacentHTML('beforeend','<option>'+esc(x)+'</option>'); });
  Object.keys(stages).sort().forEach(function(x){ $('stage').insertAdjacentHTML('beforeend','<option>'+esc(x)+'</option>'); });

  // 下拉框一变就立即筛选，不用再点“应用筛选”
  ['region','stage','est','status'].forEach(function(id){ $(id).addEventListener('change', apply); });
  var qTimer = null;
  $('q').addEventListener('input', function(){ clearTimeout(qTimer); qTimer = setTimeout(apply, 200); });

  function esc(s){ return String(s==null?'':s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;'); }

  function apply(){
    var q = $('q').value.trim().toLowerCase();
    var rg = $('region').value, st = $('stage').value, es = $('est').value, stt = $('status').value;
    filtered = DATA.filter(function(r){
      if(curSubject && r.s !== curSubject) return false;
      if(rg && r.rg !== rg) return false;
      if(st && r.st !== st) return false;
      if(es==='1' && r.est!==1) return false;
      if(es==='0' && r.est!==0) return false;
      if(stt){ var d = daysLeft(r.ae); var open = (d===null || d>=0); if(stt==='open' && !open) return false; if(stt==='closed' && open) return false; }
      if(q && (r.sch+' '+r.t+' '+r.mj+' '+r.n+' '+r.edu).toLowerCase().indexOf(q)<0) return false;
      return true;
    });
    page = 1;
    render();
  }

  function render(){
    var total = filtered.length, pages = Math.max(1, Math.ceil(total/PER));
    if(page > pages) page = pages;
    var slice = filtered.slice((page-1)*PER, page*PER);
    var people = 0; filtered.forEach(function(r){ people += (r.hc || 0); });
    var line = '共 <b>'+total+'</b> 个岗位 · <b>'+people+'</b> 人';
    if(curSubject) line += ' · '+esc(curSubject);
    $('resultLine').innerHTML = line;
    if(!total){ $('list').innerHTML = '<div class="empty">没有符合条件的岗位<br><span class="small">试试切换学科或重置筛选</span></div>'; $('pager').innerHTML=''; return; }
    var h = '';
    slice.forEach(function(r){
      var d = daysLeft(r.ae), closed = (d!==null && d<0);
      var chips = '';
      if(r.ae){
        if(closed) chips += '<span class="chip">已截止 · 原截止 '+r.ae+'</span>';
        else if(d!==null && d<=3) chips += '<span class="chip red">截止：'+r.ae+' · 临近</span>';
        else chips += '<span class="chip green">截止：'+r.ae+'</span>';
      } else chips += '<span class="chip gray">截止：以官方公告为准</span>';
      if(r.rg) chips += '<span class="chip">'+esc(r.rg)+'</span>';
      if(r.est===1) chips += '<span class="chip">事业编制</span>';
      else if(r.est===0) chips += '<span class="chip">合同制 / 非编</span>';
      if(r.src==='offcn_jszp'||r.src==='huatu_jsks') chips += '<span class="chip gray">转载</span>';
      var sub = (r.st||'') + r.s + '教师' + (r.hc ? ' '+r.hc+'名' : '') + (r.edu ? ' · '+esc(r.edu) : '');
      h += '<a class="job-card'+(closed?' over':'')+'" href="position/'+r.id+'.html">'
         + '<div class="job-head"><div class="job-title">'+esc(r.sch)+'</div><span class="tag-subject">'+esc(r.s)+'</span></div>'
         + '<p class="job-sub">'+sub+'</p><div class="job-chips">'+chips+'</div></a>';
    });
    $('list').innerHTML = h;
    var p = '';
    if(pages>1){
      if(page>1) p += '<a class="btn ghost" href="javascript:void 0" data-p="'+(page-1)+'">上一页</a>';
      p += '<span>'+page+' / '+pages+'</span>';
      if(page<pages) p += '<a class="btn ghost" href="javascript:void 0" data-p="'+(page+1)+'">下一页</a>';
    }
    $('pager').innerHTML = p;
    $('pager').querySelectorAll('[data-p]').forEach(function(a){
      a.addEventListener('click', function(){ page = parseInt(a.getAttribute('data-p'),10); render(); window.scrollTo(0,0); });
    });
  }

  $('applyBtn').addEventListener('click', apply);
  $('q').addEventListener('keydown', function(e){ if(e.key==='Enter') apply(); });
  $('resetBtn').addEventListener('click', function(){ curSubject=''; $('q').value=''; $('region').value=''; $('stage').value=''; $('est').value=''; $('status').value=''; renderChips(); apply(); });

  renderChips();
  apply();
})();

// 配色
(function(){
  var KEY='gdjszp-theme', root=document.documentElement;
  var saved=localStorage.getItem(KEY); if(saved) root.setAttribute('data-theme', saved);
  function mark(){ var cur=root.getAttribute('data-theme')||'green'; document.querySelectorAll('.tdot').forEach(function(b){ b.classList.toggle('on', b.getAttribute('data-theme')===cur); }); }
  document.querySelectorAll('.tdot').forEach(function(b){ b.addEventListener('click', function(){ var t=b.getAttribute('data-theme'); if(t==='green') root.removeAttribute('data-theme'); else root.setAttribute('data-theme', t); localStorage.setItem(KEY, t); mark(); }); });
  mark();
})();
</script>
</body>
</html>
"""


def main() -> int:
    db.init_db()
    if DIST.exists():
        shutil.rmtree(DIST)
    (DIST / "static").mkdir(parents=True)
    (DIST / "position").mkdir()
    (DIST / "announcement").mkdir()
    shutil.copy(ROOT / "app" / "static" / "style.css", DIST / "static" / "style.css")
    (DIST / ".nojekyll").write_text("", encoding="utf-8")

    client = TestClient(app)

    # 1) 首页（前端 JS 筛选）
    data = build_index_data()
    # 数据分片：每片 600 条，写入 dist/data/chunk_N.js，首页只内嵌第一片
    chunk_size = 600
    chunks = [data[i:i + chunk_size] for i in range(0, len(data), chunk_size)]
    chunk_files = []
    (DIST / "data").mkdir()
    for ci, chunk in enumerate(chunks):
        fname = "data/chunk_%d.js" % ci
        (DIST / fname).write_text(
            "window.GDJSZP_DATA = (window.GDJSZP_DATA || []).concat("
            + json.dumps(chunk, ensure_ascii=False) + ");\n",
            encoding="utf-8",
        )
        chunk_files.append(fname)
    first_chunk = chunks[0] if chunks else []
    extra_files = chunk_files[1:]  # 首页 script 里逐个加载这些
    stats = subject_summary()
    total_people = sum(s["total_people"] for s in stats)
    ann_count = db.scalar(
        "SELECT COUNT(*) FROM announcement WHERE relevant=1 AND doc_type='招聘公告' AND COALESCE(published_at,'')>=?",
        (MIN_PUBLISHED,),
    )
    # index.html 内嵌第一片 + 后台加载其余片；前端脚本改为从 window.GDJSZP_DATA 聚合
    html = INDEX_TEMPLATE.replace(
        "__EXTRA_CHUNKS__",
        "\n".join('<script src="%s"></script>' % f for f in extra_files),
    )
    html = html.replace("__DATA__", json.dumps(first_chunk, ensure_ascii=False))
    html = html.replace("__TOTAL__", str(total_people)).replace("__ANNS__", str(ann_count))
    html = html.replace(
        "window.GDJSZP_CHUNKS", json.dumps(chunk_files, ensure_ascii=False)
    )
    # “正在报名中”区块：无学科明细但正在报名的教师招聘公告
    open_rows = db.rows(
        """
        SELECT a.id, a.title, a.region, a.headcount, a.url,
               (SELECT MAX(COALESCE(e.end_date, e.start_date)) FROM exam_event e
                 WHERE e.announcement_id=a.id AND e.kind='报名') AS apply_end
        FROM announcement a
        WHERE a.doc_type='招聘公告' AND a.relevant=1
          AND a.source_id <> 'xiaohongshu'
          AND NOT EXISTS (SELECT 1 FROM position p WHERE p.announcement_id=a.id)
          AND COALESCE(a.published_at,'') >= '2026-07-01'
          AND a.title NOT LIKE '%博士%' AND a.title NOT LIKE '%高层次%'
          AND a.title NOT LIKE '%临聘%' AND a.title NOT LIKE '%合同制%'
          AND a.title NOT LIKE '%工作人员%' AND a.title NOT LIKE '%教辅%'
          AND (SELECT MAX(COALESCE(e.end_date, e.start_date)) FROM exam_event e
                 WHERE e.announcement_id=a.id AND e.kind='报名') >= date('now')
        ORDER BY apply_end ASC
        LIMIT 10
        """
    )
    open_html = ""
    if open_rows:
        items = []
        for r in open_rows:
            items.append(
                '<div style="padding:10px 0;border-bottom:1px solid var(--line-2)">'
                '<div style="font-size:14px;font-weight:600;line-height:1.5">'
                '<a href="announcement/%d.html" style="color:var(--text)">%s</a></div>'
                '<div class="small muted" style="margin-top:3px">%s%s%s · '
                '<a href="%s" target="_blank" rel="noopener">原文 ↗</a></div></div>'
                % (
                    r["id"],
                    r["title"],
                    (r["region"] or "—"),
                    (" · 招 %s 人" % r["headcount"]) if r["headcount"] else "",
                    (" · 截止 %s" % r["apply_end"]) if r["apply_end"] else "",
                    r["url"] or "#",
                )
            )
        open_html = (
            '<div class="card" style="margin-top:18px">'
            '<h2 class="card-title">还有 %d 条教师招聘正在报名中</h2>'
            '<p class="small muted" style="margin:-6px 0 12px">'
            '这些公告正在招教师，未列明具体学科（转载未附岗位表），点开看原文。'
            '</p>%s</div>' % (len(open_rows), "".join(items))
        )
    html = html.replace("__OPEN_BLOCK__", open_html)
    (DIST / "index.html").write_text(html, encoding="utf-8")

    # 2) 列表/日历页
    for url, fname in [("/announcements", "announcements.html"), ("/calendar", "calendar.html")]:
        r = client.get(url)
        (DIST / fname).write_text(fix_html(r.text, in_subdir=False), encoding="utf-8")

    # 3) 岗位详情
    pos_ids = db.rows(
        """SELECT p.id FROM position p JOIN announcement a ON a.id=p.announcement_id
           WHERE a.relevant=1 AND a.doc_type='招聘公告' AND COALESCE(a.published_at,'')>=?""",
        (MIN_PUBLISHED,),
    )
    for row in pos_ids:
        r = client.get("/position/%d" % row["id"])
        if r.status_code == 200:
            (DIST / "position" / ("%d.html" % row["id"])).write_text(
                fix_html(r.text, in_subdir=True), encoding="utf-8"
            )

    # 4) 公告详情
    ann_ids = db.rows(
        "SELECT id FROM announcement WHERE relevant=1 AND COALESCE(published_at,'')>=?",
        (MIN_PUBLISHED,),
    )
    for row in ann_ids:
        r = client.get("/announcement/%d" % row["id"])
        if r.status_code == 200:
            (DIST / "announcement" / ("%d.html" % row["id"])).write_text(
                fix_html(r.text, in_subdir=True), encoding="utf-8"
            )

    n_files = sum(1 for _ in DIST.rglob("*") if _.is_file())
    size_mb = sum(_.stat().st_size for _ in DIST.rglob("*") if _.is_file()) / 1024 / 1024
    print("导出完成：%s" % DIST)
    print("  首页岗位 %d 条，详情页 %d 个岗位 + %d 个公告，共 %d 个文件，%.1f MB"
          % (len(data), len(pos_ids), len(ann_ids), n_files, size_mb))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
