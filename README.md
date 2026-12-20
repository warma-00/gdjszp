# 广东教师招聘 · 岗位速查

一个帮你汇总广东各地中小学、幼儿园、中职、高校教师招聘公告的小网页。
自动抓取各教育局/人社局的公开公告，解析岗位表（含 PDF），按学科、城市、学段筛选，
点开岗位能看到报名方式、截止日期、笔试时间和薪资待遇。

线上地址：https://warma-00.github.io/gdjszp/

---

## 怎么跑

```powershell
cd O:\gdjszp
uv sync                                    # 装依赖（首次）
uv run uvicorn app.main:app --host 0.0.0.0 --port 8848
```

- 本机打开 http://127.0.0.1:8848
- 网页启动后每隔一天上午 9 点自动抓一次新公告

---

## 目录

- `config/subjects.yaml` —— 学科词典
- `config/sources.yaml` —— 数据源列表
- `app/` —— 采集、解析、网页
- `dist/` —— 导出后的静态站（GitHub Pages 用）

---

## 微信提醒（有新岗位时推送）

每轮采集/解析跑完后，如果出现新岗位，自动推一条微信消息。

编辑 `config/notify.yaml`：

```yaml
enabled: true
channel: wecom        # wecom | serverchan | pushplus
wecom:
  webhook: "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=..."
```

三个通道挑一个填：企业微信群机器人（最省事）、Server酱、PushPlus。

```powershell
uv run python -m app.notify --test     # 发一条测试消息，验证通道通不通
uv run python -m app.notify --dry-run  # 只看会推送什么，不真发
uv run python -m app.notify            # 立刻检查新岗位并推送
```

判断「新岗位」不看自增 id（重抓公告会删了重插），而是给每个岗位算指纹
（公告 + 学科 + 学段 + 学校 + 专业 + 学历 + 证书），记在 `notify_seen` 表，
没见过的指纹就是新岗位。首次运行会把现有岗位记为基线，不会一启用就刷屏。

---

## 改动记录

### 2026-12-20
- 新增微信提醒：采集到新岗位时推送到微信（企业微信机器人 / Server酱 / PushPlus）


### 2026-12-19
- 支持解析 PDF 岗位表，深圳南山/福田的岗位数据补齐（深圳下半年从 9 条涨到 270 多条）
- 岗位详情页补上报名方式、截止日期、薪资待遇
- 岗位卡片描述去冗余，不再重复“初中化学教师 · 初中化学专任教师”
- 首页提速：数据分片加载，首页从 1.3MB 降到 0.3MB
- 首页可切换 6 套莫兰迪配色（电脑端显示，手机端隐藏）
- 结果行显示岗位数和总人数
- 招聘更新改为每隔一天自动进行

### 更早
- 接入广东教师招聘网、华图、中公三个转载站，扩展全学科
- 支持筛选“在招/已截止”，页面返回时停在原位置
