# SJTU Daily Reader（交大校园通知日报）

总漏看藏在交大官网通知和推文海报里的截止日期，于是写了个自用脚本：每天午、晚两次抓取校内官网、核心公众号和水源社区日榜（搜狗微信泛扫可选），用 Gemini 或百炼多模态模型提炼要点、核对 DDL 并导出 `.ics` 日历，最后通过企业微信群机器人推到手机上。支持在 Windows 本机跑，也可以部署到云服务器。

## 踩过的坑与处理方式

- **企微机器人单条上限 2048 字节**：长日报按 UTF-8 字节切分（单段 ≤1900 字节），切分时保证不把 URL 从中间截断；每段投递状态写入 SQLite `outbox_chunks`，支持断点续传与回执不明时暂停核对。
- **笔记本合盖错过定时运行**：配合 Windows 任务计划程序 `StartWhenAvailable`、独立 SQLite 文件锁与 `slot_queue`，唤醒后自动补跑且避免午/晚班竞态重发；同时将国内校内源与企微直连、仅海外模型接口走代理。
- **很多通知正文没几个字，信息全在海报图里**：对纯文本偏短的带图通知自动抽图送多模态模型读图，教务与考试类优先，单批控量并在连续空识图或超时后自动停止重试。
- **大模型容易幻觉截止日期**：提取出的考试、选课、报名 DDL 必须能在对应通知正文或 PDF/DOCX 附件中核实，才写入 SQLite 7 天倒计时和 `out/deadlines.ics`；未来 DDL 有实质变化时自动把 `.ics` 文件推到群里方便手机一键导入。

## 工作流程

```mermaid
flowchart TD
    subgraph Sources["信息来源"]
        W["10 个校内官网 (静态HTML + 翻页/附件)"]
        WX["16 个核心公众号 (本地 we-mp-rss)"]
        SY["水源社区日榜 (晚班 · 只读 User-Api-Key)"]
        SG["搜狗微信 24h 泛扫 (晚班 · 可选)"]
    end

    subgraph Orchestrator["抓取与状态 (digest.py)"]
        LOCK["SQLite 独立文件锁 + slot_queue 班次交接"]
        COL["collect.py: 直连抓取 / 秀米清洗 / 魔数校验海报"]
        DB[("state.py: SQLite 状态库 (增量去重 / 版本追踪 / outbox_chunks)")]
    end

    subgraph AI["筛选与渲染 (report.py)"]
        LLM["Gemini / 百炼多模态推理 (JSON)"]
        RULE["确定性纯文本渲染 + URL 原样回填 + DDL 核验与 .ics 导出"]
    end

    subgraph Delivery["推送 (delivery.py)"]
        CHUNK["UTF-8 <=1900B 安全分片 (pending 续传 / uncertain 核对)"]
        WECOM["企业微信群机器人 Webhook (日报 / .ics)"]
        USER["个人微信 (通过企业微信插件接收)"]
    end

    W --> COL
    WX --> COL
    SY --> COL
    SG --> COL
    LOCK --> COL
    COL --> DB
    DB -->|"有新增或正文更新"| LLM
    DB -->|"无新增直接跳过"| SKIP["结束本轮 (零 API 消耗)"]
    LLM --> RULE
    RULE --> CHUNK
    CHUNK --> WECOM
    WECOM --> USER
```

## 依赖与组件

| 模块 | 说明 |
| --- | --- |
| 运行环境与语言 | Python 3.11+、Windows PowerShell / Task Scheduler（亦支持 Linux 云端部署） |
| 采集与解析 | `requests`、`beautifulsoup4`、`feedparser`、`pypdf`、`python-docx`、`cryptography` |
| 公众号上游服务 | 本地自托管 [`we-mp-rss`](https://github.com/rachelos/we-mp-rss)（已验证版本 `v1.5.3` + Playwright Chromium） |
| 持久化与并发 | SQLite（外键约束、独立文件锁、版本去重、分段投递状态表） |
| AI 推理 | `google-genai`（Gemini）或 `requests`（百炼兼容接口）与 Pillow |
| 推送通道 | 企业微信群机器人 Webhook（纯文本与 `.ics` 文件） |
| 测试 | `unittest`（覆盖采集、容错、渲染、DDL 导出、投递恢复与安全启动） |

## 目录结构

```text
.
├── digest.py                  # 主入口：双班调度、采集编排、并发锁与健康告警
├── sources.json               # 声明式信息源配置（默认 publish_enabled=false）
├── requirements.txt           # Python 依赖清单
├── .env.example               # 环境变量模板（密钥默认留空）
├── LICENSE                    # MIT 开源许可证
├── campus_digest/
│   ├── collect.py             # 多源抓取、翻页、附件文本提取、海报下载与校验
│   ├── report.py              # 双引擎多模态筛选、JSON Schema 校验与纯文本渲染
│   ├── delivery.py            # 企微 Webhook 投递、UTF-8 字节分片与状态恢复
│   ├── state.py               # SQLite 建表迁移、增量去重、outbox_chunks 与告警检测
│   └── types.py               # 核心数据结构定义
├── scripts/
│   ├── run_we_mp_rss_safe.py  # 安全启动包装器（默认回环监听、不打印环境变量、内置 Redis 强制回环且默认关闭）
│   ├── start_we_mp_rss.ps1    # 启动本地 we-mp-rss（兼容标准/子目录布局，支持参数与 WERSS_* 覆盖）
│   ├── get_shuiyuan_key.py    # Discourse 官方 RSA 授权获取水源只读 Key
│   └── register_tasks.ps1     # 注册 Windows 午班/晚班（检测到上游时附带注册 WeRSS 自启并持久化参数）
└── tests/                     # 单元与离线集成测试
```

## 快速开始

### 1. 安装依赖

```powershell
git clone https://github.com/loneranger-dai/sjtu-daily-reader.git
cd sjtu-daily-reader

python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
```

> 筛选规则与读者画像定义在 `campus_digest/report.py` 中，默认配置为交大本科生示例，可按自己的学院和关注方向直接修改。

在本地编辑 `.env`，配置项见 [.env.example](.env.example)。`sources.json` 的 `gemini_enabled` 是两个引擎共用的总开关。

- 默认 `LLM_PROVIDER=gemini`，填写 `GEMINI_API_KEY`，沿用 `GEMINI_MODEL` 和 `GEMINI_THINKING_LEVEL`。非空无效的 `LLM_PROVIDER` 会告警并回退本地简版（不跨供应商发送数据）。
- 百炼使用 `LLM_PROVIDER=openai_compat` 和 `OPENAI_API_KEY`，默认直连 `https://dashscope.aliyuncs.com/compatible-mode/v1`。只将 `OPENAI_BASE_URL` 指向可信服务，它会收到密钥和模型输入。默认 `OPENAI_MODEL=qwen3.7-plus`、`OPENAI_ENABLE_THINKING=true`、`OPENAI_TIMEOUT_SEC=180`（单次读取超时上限，秒）。Pillow 将超长图片缩至 1600 像素以内，缺少 Pillow 时会跳过超过 7 MB 的图片。
- 云端安装、预演与单写者迁移见 [腾讯云上海部署手册](deploy/CLOUD_DEPLOY.md)（当前处于实机验收阶段，暂勿直接照旧版 WeRSS 镜像切换正式生产）。

### 2. 分阶段验证（离线 -> 本地 -> 联网预览 -> 真实投递）

无需填写任何 API Key 或 Webhook 即可完成前两步验证：

```powershell
# 阶段 A：离线单元测试（不联网、不发消息）
.\.venv\Scripts\python.exe -m unittest discover -s tests -v

# 阶段 B：联网采集与本地预览（结果写入 out/*.txt，不推送企微）
# - 若所选引擎密钥为空：仍会联网采集已启用的网站/Feed/晚班数据源，但不向模型提交内容，仅运行本地简版渲染
# - 若已配置所选引擎：会向其发送官网/公众号/搜狗候选文本及触发阈值的海报图片；
#   水源社区内容受 shuiyuan_allow_gemini=false 保护，默认仅留在本机直接拼接
.\.venv\Scripts\python.exe .\digest.py --dry-run --slot noon

# 阶段 C：仅基于已有 SQLite 数据重渲染本地预览（不重新联网抓取）
.\.venv\Scripts\python.exe .\digest.py --report-only --slot noon
```

### 3. 可选：部署本地 `we-mp-rss`（公众号采集上游）

本仓库不包含上游 `we-mp-rss` 源码（已在 `.gitignore` 中排除）。如需接入 16 个核心公众号：

1. 直接克隆上游已验证标签（`v1.5.3`）到项目下的 `we-mp-rss/` 目录（启动器同时兼容标准根目录布局 `we-mp-rss/web.py` 与子目录布局 `we-mp-rss/app/web.py`）：

```powershell
git clone --branch v1.5.3 https://github.com/rachelos/we-mp-rss.git we-mp-rss
```

2. 按上游说明准备独立的 Python 环境并安装依赖后，**请通过本仓库的安全启动脚本拉起**（不要直接运行上游未修补的 `main.py`——上游 `v1.5.3` 在 Windows 下会硬编码监听 `0.0.0.0` 并打印进程环境变量）：

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\start_we_mp_rss.ps1
```

   - `start_we_mp_rss.ps1` 通过 [run_we_mp_rss_safe.py](scripts/run_we_mp_rss_safe.py) 启动：不转储环境变量，同时传入 `GATHER.MODEL=weread_mp`；HTTP **默认仅监听回环 `127.0.0.1`**（显式设置 `WERSS_HOST` 可覆盖）；内置 Redis **默认关闭**（如需开启可传 `-RedisEnabled True` 或设 `WERSS_REDIS_ENABLED=True`，且包装器本身**强制仅绑定 `127.0.0.1`**，忽略外部 `REDIS_SERVER_HOST`）。
   - 自定义路径/端口与配置读取区分：
     - `digest.py` 会自动加载 `.env` 中的 `WERSS_APP_DIR`、`WERSS_BASE_URL` 与 `WX_FEED_*`（也可通过 `--werss-app-dir` / `--werss-base-url` 覆盖）；其中 `WERSS_BASE_URL` 仅用于告警提示链接，各公众号真实拉取地址由 `WX_FEED_*` 逐条指定。
     - PowerShell 脚本（`start_we_mp_rss.ps1`、`register_tasks.ps1`）不自动解析 `.env`，而是读取进程环境变量或命令行参数；运行 `register_tasks.ps1` 时在当前 Shell 设置的 `WERSS_APP_DIR` 与 `WERSS_BASE_URL` 会按 Windows 参数规则安全转义并同步持久化到午/晚班与 WeRSS 计划任务中，其余 `WERSS_PYTHON`/`WERSS_HOST`/`WERSS_PORT`/`WERSS_REDIS_ENABLED` 持久化到 WeRSS 任务中。
   - 关于同步状态等待：官方原版 `we-mp-rss v1.5.3` 仅提供 RSS 读取，默认不生成 `data/sync_state.json`，干净安装后 `digest.py` 会自动跳过等待并直接读取 RSS；仅当在上游采集任务中额外写入 `data/sync_state.json` 时，才会启用休眠补同步等待机制。
3. 打开 `http://127.0.0.1:8001` 完成授权并订阅目标公众号后，将各公众号的 `/feed/<id>.rss` 地址填入 `.env` 的 `WX_FEED_*`。

### 4. 可选：接入水源社区（晚班只读）

```powershell
.\.venv\Scripts\python.exe .\scripts\get_shuiyuan_key.py
```

按终端提示完成 Discourse 官方授权并将生成的 `SHUIYUAN_USER_API_KEY` 与 `SHUIYUAN_USER_API_CLIENT_ID` 填入 `.env`。

### 5. 正式推送与定时调度

为防止误发真实群，公开配置 `sources.json` 默认 `"publish_enabled": false`。

```powershell
# （可选 · 会真实发消息）单独测试企业微信 Webhook 连通性，独立于 publish_enabled 开关
.\.venv\Scripts\python.exe .\digest.py --send-test

# 正式启用推送：在 .env 中填写 WECOM_WEBHOOK 并设置 PUBLISH_ENABLED=true
.\.venv\Scripts\python.exe .\digest.py --once --slot auto

# 注册 Windows 定时任务（午班 12:30 / 晚班 20:30；若检测到 we-mp-rss/web.py 或 we-mp-rss/app/web.py 会一并注册自启）
powershell -ExecutionPolicy Bypass -File .\scripts\register_tasks.ps1

# 查看推送状态 / 对 pending 记录断点续传 / 人工解除 uncertain 状态
.\.venv\Scripts\python.exe .\digest.py --delivery-status
.\.venv\Scripts\python.exe .\digest.py --retry-delivery --date 2026-12-08-evening
.\.venv\Scripts\python.exe .\digest.py --resolve-delivery submitted --date 2026-12-08-evening
```

## 实现细节

- **来源与双班**：10 个校内官网（5 个支持自动翻页，解析正文及 PDF/DOCX 附件）、16 个核心公众号（经本地 `we-mp-rss`）、水源社区日榜（Discourse 只读 `User-Api-Key`，默认不发外部模型，本地正则降噪并给校园干货加权），以及默认关闭的搜狗微信 24 小时泛扫。午班（12:30）抓官网和公众号新增，晚班（20:30）补水源热帖与可选泛扫；结合近 48 小时已刊发标题快照去重，分片按首次受理时间记账，被后续班次覆盖的旧分片不会刷新时间。
- **海报阈值与安全下载**：默认剔除空白后不足 220 字送图，标题含报名、讲座等关键词时放宽到 300 字；单批最多 8 张、8 MB；挂起海报默认 3 次空识图或超过 5 天停止补识（识出事实但漏填栏目继续保留，明确丢弃且未刊发才停止）。下载及重定向仅连接已校验的公网地址，系统 DNS 仅返回 Fake-IP 时通过阿里公共 DNS 的 HTTPS 接口补解析（仅传主机名和记录类型）。
- **渲染、日历与告警**：Python 校验模型 JSON 输出并回填原文 URL，过滤纯活动回顾与占位备注，待补抓正文的公众号文章保留复评；`out/deadlines.ics` 将明确时刻按北京时间换算为 UTC 并提前一天提醒；AI 鉴权/额度失效或连续 2 班降级时发每日去重告警。
- **分片边界与代理隔离**：单条超过 1888 字节的极端 URL 会单独省略以防阻塞其余通知；`pending` 混合段显式补发时可能带上后续班次已受理条目；`*.sjtu.edu.cn`、`127.0.0.1`、`qyapi.weixin.qq.com` 显式绕过代理直连，仅海外 API 走代理并带休眠唤醒端口探测重试。

## 核对采集和投递

- 查某一班时，先在 `logs/YYYY-MM-DD.log` 找到“执行班次”，再按班次 ID 对照 `out/` 的正文、SQLite 的 `outbox` 和 `outbox_chunks`。班次完成可能只是无新增跳过。`submitted` 表示企微接口已受理，无法判断手机端是否已读。
- 若所有官网都抓取失败，程序会在其余来源采集完、采集预算至少还剩 15 秒时复查首站。首站恢复后再抓其余站，整轮复查最多分配 60 秒。官网仍全部不可用时，报告会标明缓存来源和可查到的上次成功时间。
- 公众号 Feed 可读只说明接口返回了可解析的数据。WeRSS 仅返回标题与封面时，日志会标出数量，日报不据此判断报名开放，正文补齐后重新筛选。真实内文海报仍按原规则识图。
- 模型写入的联系邮箱须能在对应通知或附件中核实。具备完整起止时刻的海选、抢选和评教区间可补入日历，同一批次的相同节点优先使用教务处原文。历史已发日报不会因此重发或自动回填。

## 输出示例

```text
📡 交大情报雷达 2026-12-08（午班）
⏰ 12:30 | 午班 · 轻量抢票场 | gemini-4-hydrogen（thinking=medium + 已提取 0 条海报信息）

【⚡ 本轮必看重点】
1. 本周六（12月12日）举行大学英语四、六级考试，准考证打印开放至12月12日17:00，需携带身份证原件、纸质准考证及配好电池和有线耳机的调频收音机。
   原文：https://mp.weixin.qq.com/s/...

【🎓 教务与馆务】
1. 全国大学英语四、六级考试考前温馨提示
   要点：12月12日在闵行校区举行，四级09:00开考、六级15:00开考，提前半小时入场，听力放完立即收答题卡。
   上海交通大学教务处：https://mp.weixin.qq.com/s/...

【🚀 机会、讲座与活动】
1. 2026上海西岸10K赛事志愿者招募
   要点：12月27日上午西岸穹顶艺术中心，招募50名志愿者，提供接送、餐饮、80元补贴及4个劳动学时，需扫码报名并参加面试。
   交大源源：https://mp.weixin.qq.com/s/...

【📊 来源覆盖与运行状态】
• 官网静态抓取：正常 10/10
• 核心公众号 Feed：可读 16/16
```

## License

本项目基于 [MIT License](LICENSE) 开源。若二次分发时包含上游 `we-mp-rss` 代码，请遵循其上游开源协议与版权声明。
