# 决策工作台（daily_stock_analysis）

TSP 保留自己的界面和数据链路。 [daily_stock_analysis](https://github.com/ZhuLinsen/daily_stock_analysis)（MIT，提交 `ce364e457aab288863a5707e7b3df79786ad07f2`）以源码快照放在 `vendor/daily_stock_analysis/`，作为旁路服务运行。浏览器只访问 TSP，由 `backend/app/custom/dsa/` 转发到 DSA 的 `/api/v1`。

DSA 自带的 Web 和桌面界面没有打包进来。决策相关页面在 `frontend/src/custom/dsa/`，沿用 TSP 的布局、菜单、颜色和浅色 / 深色主题。

> **单位口径提醒**：DSA 的 `volume` 是**股**，主仓插件契约是**手**，两者相差 100 倍。
> 跨层拼接或互校前先读 [`docs/plugin-development.md`](./plugin-development.md) 的
> 「跨层单位对照（主仓手 / DSA 股）」。本文是 TSP 集成文，不是 vendor 上游文档。

## 怎么跑

只启动 TSP 时，侧栏「决策」可以打开，并标明服务未连接。样例只用于看版式。

一起启动 sidecar：

```bash
DSA_AUTOSTART=1 ./dev.sh
```

或单独：

```bash
./scripts/dsa.sh
```

Windows：

```powershell
$env:DSA_AUTOSTART='1'; .\dev.ps1
# 或
.\scripts\dsa.ps1
```

Docker 在现有 compose 里加了可选服务，不改变原来的单服务启动：

```bash
# 在 .env 中设置 DSA_BASE_URL=http://dsa:8000
docker compose --profile dsa up --build
```

sidecar 默认监听 `127.0.0.1:8000`，数据库放在 `data/dsa/stock_analysis.db`。`ENV_FILE` 指向仓库根目录的 `.env`，所以 TSP 和 DSA 共用一份配置。镜像时区是 `Asia/Shanghai`，本地 `scripts/dsa.sh` / `dsa.ps1` 在未设置 `TZ` 时也使用这个时区。

盘后复盘窗口（北京时间 15:30–16:00，包含 `SCHEDULE_TIME`）不要重建 dsa 容器。重建会打断正在生成的复盘。日志写在 `data/dsa/logs`（容器内 `LOG_DIR=/app/data/logs`），跟数据库在同一份已挂载目录里，重建之后还能查。

Docker 服务带健康检查：容器内 `curl -fsS http://127.0.0.1:8000/api/v1/health`。这个接口免登录，HTTP 失败或连不上都会让容器变为 unhealthy。决策页徽标每 30 秒请求 TSP 的 `/api/dsa/status`，悬停可看到同样的探测结果。

## 运行用户

dsa 和 app 使用同一对 `user: ${APP_UID:-1000}:${APP_GID:-1000}`。以前只有 app 降权，sidecar 仍是 root，每次写 `data/dsa/cache/akshare_name_map.json` 都会把宿主机文件重新变成 root。`chown` 清不掉。

已经跑过 root 版 sidecar 的机器，先停容器。生产环境 `APP_UID=1000`、`APP_GID=1001`（`id -g ubuntu`），执行：

```bash
sudo chown -R 1000:1001 data
sudo chown 1000:1001 .env
chmod 600 .env
python3 scripts/deploy_preflight.py --data-dir ./data
docker compose --profile dsa up -d --build --force-recreate
```

数字要和 `.env` 里的 `APP_UID` / `APP_GID` 一致。默认示例仍是 `1000:1000`。预检会检查 `data/dsa` 可写，以及 `.env` 的属主。`data/dsa` 还不存在时只提示，不因此失败。

容器里实际会写的位置：

| 路径 | 宿主机 | 说明 |
| --- | --- | --- |
| `/app/data` | `./data/dsa` | SQLite（`stock_analysis.db` 及 `-wal`/`-shm`）、`cache/akshare_name_map.json`、`cache/stocks.index.json`、选股缓存、`.admin_password_hash`、`.session_secret`、`logs/`（`LOG_DIR=/app/data/logs`） |
| `/app/logs` | 不单独挂载 | 镜像里这个目录仍是 `1777`，但 compose 把 `LOG_DIR` 指到已挂载的 `/app/data/logs`。重建容器不会丢掉复盘日志，也不会在仓库根目录多出一个 root 属主的日志目录 |
| `/app/reports` | 不挂载 | 研报回退文件。同样只在容器层 |
| `/app/config/.env` | `./.env` | 可写单文件挂载。观察池、定时推送和设置保存都写这份文件。见下文「为什么仍是单文件挂载」 |
| `/opt/tsp/*.py` | 仓库里的桥接文件 | 只读。`PYTHONDONTWRITEBYTECODE=1`，不会在旁边写 `__pycache__` |
| `/opt/tsp/data/ext_data/ext_hy_ths` | `./data/ext_data/ext_hy_ths` | 只读。选股读其中的 `part.parquet`。不挂整份 `data/`，避免把 `users.json` 和 `user_data/auth.json` 送进容器 |
| `/home/dsa` | 不挂载 | `HOME`。AkShare 的 `~/tk.csv`、Longbridge 的 `~/.longbridge`、fontconfig 用户缓存都在这里 |
| `MPLCONFIGDIR=/home/dsa/.config/matplotlib` | 不挂载 | matplotlib 配置和字体缓存。`XDG_CACHE_HOME`、`XDG_CONFIG_HOME` 也指向 `/home/dsa` |
| `/tmp` | 不挂载 | `TMPDIR`。分享图、临时目录走这里 |
| efinance 包内 `data/` | 不挂载 | `import efinance` 会创建该目录并写 `search-cache-v2.json`。镜像构建时把这个目录设成 `1777` |

`/root` 保持基础镜像的 `0700`，非 root 进不去，所以上面这些缓存不放在那里。回滚方式和 app 相同：把 `APP_UID` / `APP_GID` 改成 `0`，再 `docker compose --profile dsa up -d --force-recreate`。见 [deployment.md](./deployment.md)。

### 为什么仍是单文件挂载

`./.env` 同时以只读单文件挂到 app 的 `/app/.env`。Docker 的文件挂载钉住的是 inode。dsa 若用 `os.replace` 把 `/app/config/.env.tmp` 换成 `/app/config/.env`，宿主机目录项会指向新 inode，app 仍读着启动时挂上的旧 inode，定时设置和 `STOCK_LIST` 对 TSP 不可见。改成目录挂载才能让原子替换成功，但要么把仓库根目录整棵交给 dsa 写，要么把 `.env` 挪出 app 现在读取的路径。两条都会破坏这份只读视图，所以挂载方式不动。

单文件挂载上，`os.replace` 不能覆盖挂载点。当前内核和 Docker 返回 `EPERM`（`Operation not permitted: '/app/config/.env.tmp' -> '/app/config/.env'`）。#37 写的是「不能原子替换时再原地改写」，上游实现却只捕获 `EBUSY` 和 `EXDEV`，`PermissionError` / `EPERM` / `EACCES` 会直接变成设置保存 500。观察池加入、移出、批量移出、定时推送和系统设置都走 `ConfigManager.apply_updates`，所以全部失败。

现在 `EPERM`、`EACCES`、`EBUSY`、`EXDEV`，以及 `errno` 为空的 `PermissionError`，都会先把原文复制到容器层的 `/app/config/.env.bak`（`0600`），再用 `r+` 写入同一 inode、`truncate` 掉更短内容的尾部并 `fsync`。写入中途失败会按备份把原文写回去。`.env.bak` 在容器可写层，不在宿主机仓库里；进程被强杀时，这一份备份随容器层消失，宿主机 `.env` 可能停在半截内容。正常失败路径会在返回错误前恢复原文。

`/app/config` 在镜像里是 `1777`，用来创建 `.env.tmp` 和 `.env.bak`。不要把 `ENV_FILE` 指到只读的 `/app/.env`。

## ETF 轮动

决策页「ETF 轮动」里的「运行轮动」调用 `POST /api/dsa/jobs/etf-rotation`。命令固定为 `python main.py --etf-rotation --no-notify`，模式、分桶和成本只读 `ETF_ROTATION_*`，请求不能改参数。

默认模式 `blended_bucket`：用 20、60、120 日收益的平均排名给 ETF 打分（第 1 名最强），`A股:510300|510500|159915` 这个桶只留下最强的一只，红利（`512890`）、海外（`513100`）、商品（`518880`）各一只。每月最后一个交易日收盘发信号，下一交易日收盘执行。持有混合动量为正的前 3 个桶，按 60 日波动率倒数分配这 3 个名额；入选不足 3 个时，空出来的仓位才买入 `511880`（分桶列显示「防守」）。单边成本 10 bp。组合回撤风控有钩子，默认关闭。持仓表的「分桶」列显示桶名（如红利、海外、宽基、行业、防守），不显示 ETF 代码。

`ETF_ROTATION_MODE=equal_weight` 改为 6 只 ETF 等权、每月再平衡。`legacy` 是原来的周频、单窗口、前 2 名规则。

日线按各数据源自己的优先级取值，`TICKFLOW_PRIORITY` 数字越小越优先。这次请求会向 TickFlow 要前复权，不改全局的 `TICKFLOW_KLINE_ADJUST`。优先级不如其他源时不会抢到第一位。

TSP 的 app 镜像里没有 `vendor/daily_stock_analysis`。在这个镜像里，接口不会在 app 容器中找解释器，而是请求 sidecar 的 `POST /api/v1/tsp/etf-rotation`。该入口由 `dsa_bootstrap.py` 在 DSA 导入自己的 API 时挂上，并在 sidecar 的工作目录里执行上面的命令。因此需要 `docker compose --profile dsa`，且 `DSA_BASE_URL=http://dsa:8000`。app 服务不挂载 Docker 套接字。

这个入口即使在 `ADMIN_AUTH_ENABLED` 关闭时也不匿名开放。请求必须带 `X-TSP-Internal-Token`，值与 `.env` 里的 `DSA_INTERNAL_TOKEN` 相同（至少 16 位可见 ASCII）。TSP 转发时自己加上这个头，浏览器拿不到密钥。没配、太短或不相等都返回 401，不执行命令。`DSA_HOST` 改成对外地址时也一样。

本机仓库里已经有 `vendor/daily_stock_analysis/main.py` 和解释器时，仍由 TSP 进程直接执行。没有这份源码、sidecar 也没连上时，接口返回 `ok: false` 和原因，不会改用系统里的其他 Python。单次运行超过 180 秒会按超时失败。

规则在 `vendor/daily_stock_analysis/src/core/etf_rotation.py`。上游没有单独的 ETF 轮动 HTTP 接口，TSP 仍通过上面的固定命令执行。决策页用返回里的 `result` 画信号日、模式、持仓权重和得分、上次与下次调仓；原始输出收在「运行日志」里。

### 验收回测（2021-01 至 2026-10-09，单边 10 bp）

这是该窗口、该成本下的验收基线，不是下一次实盘运行的保证。数据源或复权变化后，数字可以偏离。

| 模式 | 年化 | 最大回撤 | 夏普 |
| --- | --- | --- | --- |
| blended_bucket，每月，前 3 | 12.6% | -20% | 1.00 |
| equal_weight，每月 | 9.5% | -17.7% | — |
| legacy | -4.8% | -46% | — |

## 量化回测证据

`backend/app/custom/dsa/quant_evidence.yaml` 保存 TSP 机械回测对六类 DSA 技能的对照（均线金叉、缩量回踩、放量突破、多头趋势、龙头、底部放量）。窗口是 2026-07-08 至 2026-10-08，全市场 5882 只，同期基准 -4.00%。数字来自当时的回测报告，负收益是无差别执行的基准线，不是禁用令。

`scripts/dsa.sh`、`scripts/dsa.ps1` 和 `docker compose --profile dsa` 会在启动 `main.py` 之前装上钩子，只给同名技能的提示末尾追加一段「量化回测参考」。`wave_theory` 等未收录技能保持原文。本地脚本在变量未设置时使用仓库内文件；`.env` 或环境里写成 `off`，或文件缺失时，不追加，也不影响 sidecar 启动。Compose 把该变量固定成容器内的 `/opt/tsp/quant_evidence.yaml`，避免 `.env` 里的宿主机路径进容器；要在 Docker 里关闭，把这一项改成 `off`。证据文件不放进 `vendor/daily_stock_analysis/strategies/`，那个目录会被当成策略加载。

决策仪表盘读取 `GET /api/dsa/quant-evidence` 展示同一份摘要。直接在 vendor 目录里执行 `python main.py` 不会经过这个钩子。

## 选股行业

均衡多因子按行业分散。同花顺表是三级名称，例如 `交通运输-物流-航运` 和 `交通运输-铁路公路-铁路运输`。分桶先按策略里的关键词匹配整段名称；都对不上时，用第一级行业（按 `-`、`－`、`／`、`/` 等切开后的第一段）。中远海控和大秦铁路都是交通运输，因此共用一个名额，而不是各占一桶。`电力设备-光伏设备-…` 这类名称里已经有关键词（光伏）时，仍进原来的关键词桶。

行业来自 TSP 扩展数据 `data/ext_data/ext_hy_ths/part.parquet`。在板块分析里获取「扩展行业」之后才有这份文件。`INDUSTRY_MAP_FILES` 不设置时，本机 sidecar 会使用仓库里已经存在的这份文件。Docker 只把 `./data/ext_data/ext_hy_ths` 只读挂到 `/opt/tsp/data/ext_data/ext_hy_ths`，并把该变量写成 `/opt/tsp/data/ext_data/ext_hy_ths/part.parquet`，避免 `.env` 里的宿主机路径进容器。不挂整份 `data/`，密码哈希和会话令牌留在宿主机。这个目录在服务器上已经存在，属主是运行用户。文件还不存在，或变量写成 `off` 时，选股继续，只是没有这张表。要换别的 CSV、JSON 或 Parquet，在本机设置这个变量（多个文件用逗号分隔）；Docker 里以 compose 的容器路径为准。

sidecar 用 pyarrow 读这份 Parquet。已经建好的 DSA 虚拟环境需要重装依赖，Docker 需要重新构建 `dsa` 镜像。

## 资讯桥

热门事件采集的资讯可以进入 DSA 情报库，供个股分析、情报页、大盘复盘和定时推送使用。不改 `vendor/daily_stock_analysis`。`dsa_bootstrap.py` 启动时加载同目录的 `news_bridge.py`，运行时放行情报源类型 `tsp`，并只允许访问配置好的 TSP feed 地址。

每个采集源各建一个情报源：钉钉作文实时、知识星球、ima爱分享、财联社、华尔街见闻、格隆汇、ETF领航者、CNBC、MarketWatch、华尔街日报市场、彭博、SEC 8-K。知识星球可以配置多个星球，情报源仍是一个；条目里的星球名称随热点和推送展示。已经建好的「知识星球纳指星球调研」会继续沿用，不会再新建一份。每条资讯除市场范围外，按股票和板块再写一行，标签因此能被个股分析命中。另有「TSP热门候选」，大盘复盘合并新闻时插到前面。外文源只传标题和摘要。ima 券商研报进入情报库的也只是标题和短摘要；个股分析上下文另外从研报表读最近几篇的标题和摘要。

`NEWS_DSA_FEED_TOKEN` 留空、TSP 没开或网络失败时只记日志，DSA 照常启动。不打开 `NEWS_INTEL_AUTO_FETCH_ENABLED`。Docker 设置 `TSP_NEWS_BASE_URL=http://app:3018` 并只读挂载桥文件；本地脚本默认 `http://127.0.0.1:3018`。采集开关和宿主机步骤见 [news-sources.md](./news-sources.md)。

同一启动钩子还会加载 `fund_flow_bridge.py`。令牌和主机与资讯桥相同，读取 `GET /api/fund-flow/dsa-context`，把已落盘的主力净流入、板块排名和南向净流入插到大盘复盘新闻前面。没有数据或请求失败时不插入。资金进出本身的开关见 [fund-flow.md](./fund-flow.md)。

同一启动过程还会装上 `json_finite.py`。DSA 模块能导入时，它把工具结果和工具参数里的 `NaN` / `Infinity` 收成 JSON 的 `null`。已经是字符串的内容原样保留，包括普通说明。不改 vendor，也不改钉住的上游提交。

## 个股上下文

`analysis_bridge.py` 在同一启动钩子里装上。个股分析（含 Agent）读取本地情报之前，会向 `GET /api/dsa/stock-context` 要一段短文本，放进新闻上下文的前面。令牌仍是 `NEWS_DSA_FEED_TOKEN`。没配令牌、TSP 没开或某一段读失败时，分析继续，失败的那段标成缺失。拉取超时 3 秒。TSP 对同一只股票的这段文本缓存约 30 秒。

这段文本有四块，总长不超过约 1800 字：

| 块 | 内容 | 给模型的用法 |
| --- | --- | --- |
| 题材催化 | 对上这只股票的热门事件：标题、时间、类型、热度、方向、是否加红、板块名 | 写入「相关热点」和「板块行业分析」 |
| 盘口确认 | 竞价涨跌幅、量比、是否已确认、交易阶段 | 盘前和 9:25 前的集合竞价标成未确认，不能当成已经验证的盘面 |
| 加红资讯 | 近 48 小时加红稿，标成高优先级 | 每一条都要出现在「利好催化」或「风险警报」，并保留标题 |
| 主力资金 | 最近 5 到 10 个交易日的主力净流入，以及今日行业（和相关概念）资金排名 | 不足 5 日、数据日过旧或没有落盘时写明，不把空值写成 0 |

竞价涨跌幅用当日原始开盘相对前一日原始收盘。日 K 里的前复权开盘会先按同一根 K 的 `raw_close / close` 换回原始价。量比在竞价阶段用近 5 日均量的 10/240，连续竞价用已经走过的分钟占比。热门事件超过 6 小时、资金数据日早于今天 3 天，标成过期。

Docker 把 `analysis_bridge.py` 只读挂到 `/opt/tsp/analysis_bridge.py`。

## 价位提醒

分析保存后，桥把理想买入、止损、目标价 `POST` 到 `/api/dsa/sniper-lines`。TSP 按股票记下这三条线。同一只股票的新分析会换掉旧线；没有解析出价位时保留上一份。分析时间超过 5 个自然日的线不再使用。

盘中由现有行情轮询评估，只用本轮已经拿到的原始价，并且只看有线的代码。理想买入和止损是从上向下碰到线，目标价是从下向上碰到线。当天第一笔相对前收（或上一交易日最后一笔）穿过价位时照样推送，正文注明开盘跳空；没有前收时第一笔只记账。同一天里之后的穿越不写开盘跳空。触发后用资讯采集里配置的钉钉机器人推送，同一条线 30 分钟内不重复。推送不在行情线程里发。没配机器人时只记日志。

设置 → 实时监控 → 推送通知里的「DSA 价位提醒」默认开启。关掉后不再推送。K 线买卖点的「DSA价位」同时画本地提醒线和 DSA 报告里的支撑、压力；同一种价位以本地为准。理想买入用红涨色，止损用绿跌色，目标价用紫色，和橙色压力线分开。

## 定时分析

不使用 GitHub Actions。每日任务由 sidecar 进程内的调度器执行：`python main.py --serve-only` 在 `SCHEDULE_ENABLED=true` 时会恢复任务，但不会在启动时立刻分析。

| 变量 | 默认 | 作用 |
| --- | --- | --- |
| `SCHEDULE_ENABLED` | `false` | `true` 后按下面的时刻跑 |
| `SCHEDULE_TIME` | `18:00` | 上海时间，24 小时制 `HH:MM` |
| `SCHEDULE_RUN_IMMEDIATELY` | `false` | 保持 `false`，避免重启容器就打一轮 |
| `TRADING_DAY_CHECK_ENABLED` | `true` | 非交易日跳过 |
| `MARKET_REVIEW_REGION` | `cn` | 大盘复盘市场。自托管 A 股用 `cn` |
| `STOCK_LIST` | 空 | 要分析的代码，逗号分隔 |

决策页「定时推送」可以改这些值。保存会写回 `.env`，并让 sidecar 重新加载调度，所以 Docker 里该文件是可写挂载。多个时点以页面上的一个时刻为准，保存后 `SCHEDULE_TIMES` 与 `SCHEDULE_TIME` 相同。

结果写入 DSA 历史，决策仪表盘能看到。推送走 `.env` 里的 `FEISHU_WEBHOOK_URL`、`WECHAT_WEBHOOK_URL`、Telegram、Discord、Slack、邮件等，不改 TSP 设置页里的监控渠道。页面上的「生成研报」仍然 `notify=false`；定时任务按这些渠道发送（见下方「浏览器上游只读」——页面上的「立即跑一轮」已从浏览器侧撤下）。

观察池就是这份 `STOCK_LIST`。仪表盘上可以单条或批量移出，之后定时任务不再分析这些代码。已有分析卡片不会跟着消失。

卡片本身存在 DSA 的 `analysis_history`。移出是软删除（`dismissed_at`），列表和详情不再返回，回测关联仍留在库里。同一天重复生成的大盘复盘，列表只给最新一条。`POST /api/v1/history/read` 标已读，`POST /api/v1/history/dismiss` 按主键、已读或早于 N 天移出。浏览器只打 TSP 的 `/api/dsa/upstream/...`，要有面板登录；转发层再带 DSA 会话访问上游。

### 浏览器上游只读与写方法白名单（system / portfolio + 10 条 POST）

`/api/dsa/upstream/*` 对前缀 **`system`** 和 **`portfolio`** **只放行 GET**（含 HEAD）。非 GET → **HTTP 405**，`detail` 写明「… 上游代理仅允许 GET（浏览器侧只读）；写操作请走服务端入口。」，**不**转发到 DSA。

其它前缀的写方法走**精确白名单**：`POST` 仅放行前端实际使用的 10 条路径 —— `history/dismiss`、`history/read`、`stocks/watchlist/remove-batch`、`analysis/market-review`、`analysis/analyze`、`intelligence/sources/fetch-enabled`、`screening/screen`、`agent/chat`、`backtest/run`、`stocks/parse-import`；其余 `POST` 及全部 `PUT` / `PATCH` / `DELETE` → **HTTP 405** 且不转发。

| 面 | 行为 |
|---|---|
| `GET /api/dsa/upstream/portfolio/risk` | 照常转发，持仓风险面板用它 |
| `GET /api/dsa/upstream/system/…`（含 `config/export`） | 照常转发（只读；字段脱敏另议） |
| `POST/PUT/PATCH/DELETE` 打 system / portfolio | 405，一个字节都不出网关 |
| `POST` 打上面 10 条精确路径 | 照常转发 |
| 其它写方法（`PUT` / `PATCH` / `DELETE` 及未列出的 `POST`） | 405，一个字节都不出网关 |

**闸在 `routes.upstream`，不在 `proxy.forward()`。** 这一点是硬约束：定时任务的保存（`PUT /api/dsa/schedule`）服务端内部要 `forward("PUT", "system/config")`，在 `forward` 里全局拒写会把这个正常功能一起打断。

页面侧对应的两处变化：

- 定时任务面板的「立即跑一轮」、通知渠道的「发送测试」两个按钮**恒禁用**，并明示「浏览器上游已收窄为只读」。它们原本就是经上述 system 前缀 POST 出去的，收窄后必然 405 —— 留一个点了就报错的按钮比没有更糟。
- 定时设置的读取与保存走 TSP 自有 `/api/dsa/schedule`，**不受影响**。

401 与 405 是两件事：401 是没登录，405 是这个资源不支持该方法（资源本身可读）。看到 405 说明路径写对了，只是方法要换 GET。

> 仅供研究，不构成投资建议；执行须人工确认。红涨绿跌。

### 定时复盘独立钉钉机器人

**独立 webhook 是定时复盘的硬门槛。** 不配就不发，也不会改发到别处。

同一份复盘正文（`notify_market_review_text`）有三个入口会复用：`SCHEDULE_TIME` 的复用推送、个股+大盘的合并摘要、「立即跑一轮」。三条都只走下面这一个键。

| 变量 | 必填 | 作用 |
| --- | --- | --- |
| `DSA_REVIEW_DINGTALK_WEBHOOK_URL` | 复盘钉钉外发时必填 | 定时复盘 / 日摘要钉钉通道的**唯一** webhook |
| `DSA_REVIEW_DINGTALK_SECRET` | 可选 | 该机器人的加签密钥，空 = 未开启加签 |

钉钉的解析现在分两条路：

| 路径 | 用哪个 webhook | 门控 |
| --- | --- | --- |
| 资讯热点/异动 | `DINGTALK_WEBHOOK_URL` | `NEWS_PUSH_*` |
| BSS 买卖信号 | `DINGTALK_WEBHOOK_URL` | `PUSH` ∧ `BUY_SELL_SIGNALS_DINGTALK` ∧ URL 非空 |
| DSA 狙击价位线 | `DINGTALK_WEBHOOK_URL` | 30 分钟自冷却 + 前缀 |
| **定时复盘 / 日摘要** | **`DSA_REVIEW_DINGTALK_WEBHOOK_URL`** | 本键存在 + 日 cap |
| DSA 其它渠道（飞书/企微…） | 既有 DSA env | 未改 |

不配 `DSA_REVIEW_DINGTALK_WEBHOOK_URL` 时，那次复盘推送返回 `status=skipped`、`reason=review_webhook_not_configured`、`attempts=0`，写进 `notification_runs`，日志里说明「已跳过外发（不会发到资讯/买卖共群）」。**旧 `DINGTALK_WEBHOOK_URL` 非空也不会顶替**——那正是这个键要分开的原因。

把复盘键填成和 `DINGTALK_WEBHOOK_URL` 一样的值是可以的（同一个机器人是显式选择），但会打一条 warning：两个用途共用一个群，注意力竞争还在。

**每自然日最多成功发一条**（Asia/Shanghai）。首个成功外发后，同一天再触发直接 `reason=daily_cap_reached`、`attempts=0`。发送失败和 skip 不占额度，所以偶发网络问题不会把当天额度烧掉。`SCHEDULE_TIME`、合并推送、「立即跑一轮」共用这一份额度。

额度落在 DB 同目录的小 JSON：

```
Path(database_path).parent / "market_review_dingtalk_daily_cap.json"
```

默认 `database_path=./data/stock_analysis.db`，容器里就是 `/app/data/market_review_dingtalk_daily_cap.json`——和 `market_review.lock` 同一个卷，重启换容器也还在。

```json
{
  "schema_version": "1",
  "tz": "Asia/Shanghai",
  "days": {
    "2026-10-26": {
      "success_count": 1,
      "last_success_at": "2026-10-26T18:05:00+08:00"
    }
  }
}
```

文件坏了或读不出来时按 0 处理（允许发一条）并打 warning，**不会**因此回落旧 webhook。只保留最近 14 天的键。想手动解除当日限制，删掉文件或把当天那条 `success_count` 改成 0。

`NOTIFICATION_DAILY_DIGEST_ENABLED` 与本机制**无关**。那个开关在上游是 reserved，打开只会 warning、不发摘要。这边的限流由 DSA 自己管，别指望互操作。

> 仅供研究，不构成投资建议；执行须人工确认。

## 使用率漏斗第1步（gdsa）

> 仅供研究，不构成投资建议；执行须人工确认。

这一节对应批次 `20261025gdsa`：把「DSA 有没有人用、卡在哪一层」做成**本机可见的计数**，并让侧栏「决策」项显示服务到底通不通。**只做计数与展示**，向导、场景入口、狙击主按钮、定时推送语义都不在本拍。

### 四层漏斗

| 层 | 键（`localStorage`） | 语义 | 本拍状态 |
| --- | --- | --- | --- |
| L1 启用 | `tsp.dsa.funnel.enabled_seen` | 曾见 `status.enabled === true`，置 `'1'`，不回退 | 已实现 |
| L2 可达 | `tsp.dsa.funnel.reachable_true_count` / `..._false_count` | 每次 status 拉取完成按 `reachable` 二选一 +1 | 已实现 |
| L3 打开 | `tsp.dsa.funnel.open_workspace_count` | 打开决策页 +1（每个组件实例只计一次） | 已实现 |
| L4 留存动作 | `tsp.dsa.funnel.core_action_count` | 研报 / 问股 / 狙击登记这类核心动作 | **已钉死**（`nailed`，见 gdsa2 节） |

计数**只落本机**，不上报第三方，也不进买卖信号（`buy_sell_signals`）的 persist / push / dingtalk 链路。前缀统一 `tsp.dsa.funnel.`，清空只需删掉这一组键。

节流口径：L2 只跟随既有 `refetchInterval: 30_000` 的 status 结果写入，按 `dataUpdatedAt` 去重 —— 同一份 fetch 结果重复渲染不会重复 +1，也不另开更密的循环。

> L1 / L4 这两个键**不是**「各一层计数递进」。L1 是布尔置位（`'1'`，不回退），L4 是动作计数。
> 批次 `20261025gdsa2` 起 L4 已钉死枚举并在成功路径自增（`nailed`），详见下文「使用率后排」一节。

### `enabled` ≠ `reachable`

后端的 `enabled()` 约等于 `bool(DSA_BASE_URL)`（`backend/app/custom/dsa/proxy.py`）。只要 `.env` 写了 `DSA_BASE_URL`，它就**近乎恒真**；真正代表服务活着的是 `health()` 撑起来的 `reachable`。

所以：

- 侧栏「决策」项尾部的状态点、页内徽标、设置区诊断，**一律以 `reachable` 为准**；
- `reachable === true` → 已连接；`false` → 未连接（悬停显示 `detail`）；还没拿到结果 → 「检测中」，不给结论；
- **禁止**把 `enabled === true` 画成「已就绪 / 已连接」——那会把人送进一页看起来坏掉的决策页。

侧栏状态点走的是扩展通用 API：`extensions/types.ts` 的 `FrontendExtensionNavigation.accessory?: ComponentType`。`Layout.tsx` 只把它当 `ComponentType` 渲染（与 `MonitorBadge` 同一种旁路），**核心包不 import `@/custom/dsa`**。原来那个静态 `badge: 'AI'` 保留 —— 它只表示「这是 AI 决策区」，不表示服务可用。

### 设置区「漏斗自诊断」

「用量配置」页新增一个独立标题的面板，展示当前 `enabled` / `reachable` / `detail` 与上面四层计数。

它与上游 LLM token 用量（`UsageSummary`，`data-usage-summary`）**分标题、分容器**：token 用量仍归 `UsageSummary`，漏斗诊断用自己的 `data-dsa-funnel-diagnostics`。两者不混名、不互相覆盖。

### pending 与红线

| 标记 | 含义 |
| --- | --- |
| `data_pending` | 没有生产多日采样，任何比率结论都不成立 |
| `design_pending` | L4 动作枚举未钉，只留槽 |

明确不做、也不许写进文案的：**可达率 xx%**、**打开率已达标**、**使用率已测通**、**DSA 正式可推**。本机计数只能说明「这台机器上发生过什么」，推不出使用率。

### 软提醒（7 条，不降档）

1. **`enabled` ≈ 恒真**：默认 `DSA_BASE_URL` 下 `enabled()` 常为真，导航与「是否可用」文案必须以 `reachable` 为准。
2. **使用率是部署者自用的漏斗诊断**，不是多租户增长看板；禁假百分比「已测通」。
3. **LLM `UsageSummary` ≠ 漏斗计数**：设置区必须分标题，不得覆盖或冒充上游 token 用量。
4. **#210 勿抢合**：本拍相对 `9dfba4ed…` 开工，不依赖放量 PR 的字节。
5. **生产三 env 不动**（`BUY_SELL_SIGNALS_PERSIST` / `PUSH` / `DINGTALK`）；合入 ≠ 部署；飞书已取消，勿开新通道。
6. **向导 / 场景 / 狙击未补读三文件前不开**（`DecisionWorkspace.tsx` / `sniper_alerts.py` / `schedule.py`）。
7. **计数本地 only**：不进 BSS persist / push / dingtalk；DSA 定时与狙击的钉钉复用另拍。

### 边界

- 后端 `GET /api/dsa/status`、`proxy.py`、`routes.py` **行为零改**；本拍只消费既有契约。
- `sniper_alerts.py` / `schedule.py` **零碰**（另拍前置必读）。
- 默认不部署；合入另等盘后口令。

## 使用率后排（gdsa2）

> 仅供研究，不构成投资建议；执行须人工确认。

这一节对应批次 `20261025gdsa2`，在 #211（`gdsa` 第1步）之上做**窄开**：把上一拍留的
四个 `design_pending` 里能落地的那个（L4 动作枚举）钉死，并把「怎么开」「开了看哪」
「点哪个按钮」补成人能走通的路径。**不新增信息架构，不改 SECTIONS，不改推送语义。**

### 一、启用向导 —— 检查清单，不是一键开关

设置区「启用向导」面板（`DsaEnablementChecklist.tsx`）给四步：

| # | 步骤 | 判定方式 |
| --- | --- | --- |
| ① | 配 `DSA_BASE_URL` | 人工确认（页面不回显密钥） |
| ② | `docker compose --profile dsa up --build` | 人工确认；命令可一键复制 |
| ③ | 看 `/api/dsa/status` 的 `reachable` | **由面板实时探活给出**（三态） |
| ④ | （可选）定时 `18:00 Asia/Shanghai` | 与盘中 BSS 推送时段不同 |

**为什么不做「一键开」按钮**：生产默认关是刻意的；前端也没有权限去改 `.env` 或跑
compose（能跑才是事故）。检查清单 + 可复制命令就够过验收，真一键脚本属
`design_pending`（形态待定）。

**关掉之后会怎样** —— 文案钉死这一句：关掉 profile（容器不再起）、并清掉或停用
`schedule.enabled` 之后，**不应再预期**收到 DSA 的定时研报或狙击价位提醒。
措辞是「不应预期」而不是「保证不会」，因为页面读得到的 `schedule` 配置在服务不在时
只是「看得见跑不了」，把它读成「还在推」是常见误判。

`docker-compose.yml` 的 `profiles: ["dsa"]` **保留原样**，本拍没有、也不会去掉它。

### 二、两个场景入口的降级

`stock-preview.footer`（个股预览页脚）与 `watchlist.toolbar`（自选工具栏）现在按
`reachable` 三态处理：

| status | 表现 |
| --- | --- |
| `reachable === true` | 正常进入 `/dsa?section=reports&code=<symbol>` |
| `reachable === false` | 灰字「决策服务未连接」，**无链接**；自选侧是 `disabled` 按钮 |
| 未拿到结果 / 请求失败 | 灰字「检测中」，**不猜** |

`enabled` **不参与判定**（恒真）。降级分支与正常分支形状等高，避免 status 到达前后页面抖动；
插槽自身请求失败也只是降级成一行字，**绝不把宿主页面打白** —— 这两个是本仓最热的页面。

### 三、登记狙击线（价位线，不是监控规则）

Reports 区新增「登记狙击线」面板：填股票代码 + 三个价格（理想买入 / 止损 / 目标），
`client.ts` 的 `registerSniperLines` 打 `POST /api/dsa/sniper-lines`。

- 字段与后端 `SniperLineRequest` 逐一对齐（snake_case），路由与 `register` 的行为**零改**；
- **`reachable` 门控**：不可达时按钮 `disabled` 并给旁注，不假装成功；
- **与「决策预警（alerts / rules）」分名**：这是**价位线**（三个价格，到价提醒），
  不是能配条件/周期的监控规则引擎。两者文案上不混用；
- **三价全空时前端直接拦住**：那种请求发出去必然是 `replaced: false`，白跑一趟；
- **`replaced: false` 不是错误**：后端在没解析出有效价位时会**保留旧线**并如实返回。
  UI 必须明说「没生效，旧线还在」；渲染成「成功」是这拍最要防的谎。

价位目前由用户手填；从报告里自动解析三价属 `design_pending`（G4）。

### 四、L4 动作枚举 —— 已钉死（`nailed`）

上一拍 `DSA_FUNNEL_L4_STATUS` 是 `design_pending`，L4 只留槽不自增。本拍解除：

| action | 成功触发点 |
| --- | --- |
| `report_submit` | Reports「生成研报」mutation 的 `onSuccess` |
| `chat_send` | 问股「发送」mutation 的 `onSuccess`（拿到回复） |
| `sniper_register` | 登记响应 `replaced === true` **或** `lines.length > 0` |

- `DSA_FUNNEL_L4_STATUS = 'nailed'`，`DSA_FUNNEL_PENDING.l4_action_enum_design_pending = false`；
- `bumpCoreAction(action)` 让 `core_action_count` +1，并写分动作键
  `tsp.dsa.funnel.action.<action>`；总槽恒等于分键之和；
- **只在成功回调里 bump**：失败、被 `disabled`、不可达一律不计 —— 点了个灰按钮不是留存动作；
- 设置区诊断区 L4 行显示**真实次数** + 三个 action 的明细与说明，不再写「槽位空」。

> **`nailed` ≠ 「使用率已测通」。** 次数没有分母：不知道多少人装了、多少人看见过决策页，
> 所以推不出任何比率。这一层现在能答的是「这台机器上这三个动作成功过几次」，
> 不是「多少人用了」。G1（生产多日采样）仍然 `data_pending`。

### 五、`alert_text` 来源前缀

价位线提醒和买卖信号（`buy_sell_signals`）走的是**同一个**钉钉 webhook
（`sniper_alerts._dingtalk_send` → `app.news.dingtalk.send_markdown`）。两边都是
「某只票到价了」的短消息，群里刷起来分不清谁发的。

本拍给 `alert_text` 的**标题与正文首行**加来源前缀 `ALERT_SOURCE_PREFIX = "DSA价位"`：

```
DSA价位 理想买入 贵州茅台          ← 标题（仍受 64 字符上限约束）
### DSA价位 · 理想买入             ← 正文首行
```

**这只做了分流，没做限流。** 两套推送各自的频率控制、以及要不要合并去重，是独立的
一拍（`design_pending`；缺真实的群里推送密度样本）。不挡本按钮合入。

### 六、本拍不做（`design_pending`）

| # | 项 | 为什么不在这拍 |
| --- | --- | --- |
| G2 | 异动详情「让 DSA 分析」 | 异动页（`AbnormalMoves`）没有挂载点，`FrontendSlotContextMap` 只有三个 slot 名。硬塞等于让核心页 import DSA —— 那条线不许越。**先另拍做通用 slot + 挂载点，再谈 DSA 注册** |
| G4 | 从报告自动解析三价 | 最小可用是手填；自动解析要处理报告结构漂移 |
| G5 | 狙击与 BSS 钉钉独立限流/合并 | 见上一节 |
| G6 | 向导「一键开」真按钮 | 检查清单 + 可复制命令已够；见第一节 |

### 七、软提醒（8 条，不降档）

1. **`enabled` ≠ `reachable`**：入口与主按钮可用性以 `reachable` 为准；禁止用恒真 `enabled` 冒充就绪。
2. **使用率 = 部署者自用漏斗诊断**，不是多租户增长看板；禁假百分比「已测通」。
3. **alerts（决策预警）≠ sniper（价位线）**：文案分名；价位线（理想买入/止损/目标）≠ 监控规则引擎。
4. **生产三 env 不动**；合入 ≠ 部署；飞书已取消，勿开新通道、勿宣传飞书为推荐通道。
5. **异动无 slot 不空开**：本拍只加深既有两插槽；异动入口 `design_pending`。
6. **钉钉前缀先于限流**：`alert_text` 来源前缀本拍做；限流合并策略大改另拍（`design_pending`）。
7. **关闭 DSA 后预期**：关 profile / 停用 `schedule.enabled` 后不应再预期 DSA 定时/狙击推送；默认定时 `18:00 Asia/Shanghai` 与盘中 BSS 推送时段不同。
8. **默不部署**；合入另等盘后口令（经 Grok Bot）。

（继承 #211，保持不降档）**LLM `UsageSummary` ≠ 漏斗计数**：分标题，勿覆盖；
**计数本地 only**，不进 BSS persist / push / dingtalk。

### 八、边界

- `POST /api/dsa/sniper-lines` 与 `SniperLineRequest`、`register` **行为零改**；本拍只加 `alert_text` 前缀。
- `schedule.py`、`proxy.py`、`routes.py` **零改**；`docker-compose.yml` **零改**。
- 生产三闸（`BUY_SELL_SIGNALS_PERSIST` / `PUSH` / `DINGTALK`）**零碰**；`buy_sell_signals/` 零碰。
- 核心包（`components` / `pages` / `lib` / `extensions`）**不 import** `@/custom/dsa`。
- 默认不部署；合入另等盘后口令。

## 分享图

`docker compose --profile dsa up --build` 使用的镜像安装了 `wkhtmltopdf`（含 `wkhtmltoimage`）和 `fonts-noto-cjk`，并执行 `fc-cache`。个股研报里的「分享图」在页内生成 PNG。工具缺失或渲染失败时，按钮下方显示上游返回的原因，不会把浏览器带到一份 JSON。

## 环境变量

集成自身：

| 变量 | 作用 |
| --- | --- |
| `DSA_BASE_URL` | 上游地址。默认 `http://127.0.0.1:8000`。设为空字符串则页面保持未启用 |
| `DSA_AUTOSTART` | `1` 时 `dev.sh` / `dev.ps1` 拉起 sidecar |
| `DSA_PORT` | sidecar 端口，默认 8000 |
| `DSA_PYTHON` | 本机跑 ETF 轮动所用的解释器。未设置时用 `vendor/daily_stock_analysis/.venv`。Docker 下由 dsa 服务执行，不读这一项 |
| `DSA_INTERNAL_TOKEN` | ETF 轮动入口的共享密钥，请求头 `X-TSP-Internal-Token`。至少 16 位可见 ASCII。TSP 与 DSA 用同一份 `.env`。留空则该入口拒绝执行 |
| `SCREENING_ENABLED` | 默认 `false`。设为 `true` 后决策页「多市场选股」可用。关闭时上游返回 `screening_disabled` |
| `EFINANCE_PRIORITY` | efinance 在日 K 路由中的优先级，数字越小越优先。建议 `EFINANCE_PRIORITY=3`：TickFlow 默认优先级是 2，efinance 默认 0 会排在它前面；设为 3 后 TickFlow 先于 efinance。AkShare 默认仍是 1。已登记指数的日 K，以及实时行情，不使用这个值。改完后重启 sidecar |
| `DSA_UPSTREAM_COOKIE` | DSA 打开 `ADMIN_AUTH_ENABLED` 后转发给上游的 Cookie。未配置 `DSA_PASSWORD` 时只使用这一项 |
| `DSA_PASSWORD` | 上游管理密码。配置后由转发层登录并缓存会话，过期时间跟随 Set-Cookie，提前刷新。留空则行为与只配 Cookie 时相同。不要把真实密码写进仓库 |
| `TSP_QUANT_EVIDENCE_FILE` | 机械回测证据 YAML。启动脚本和 compose 默认指向仓库内文件。`off` 关闭注入 |
| `TSP_NEWS_BASE_URL` | DSA 拉取 TSP 资讯的地址。Compose 固定为 `http://app:3018`，本地默认 `http://127.0.0.1:3018` |
| `NEWS_DSA_FEED_TOKEN` | 资讯 feed 令牌。TSP 与 DSA 用同一份 `.env`。留空则不拉取 |
| `DSA_TIMEOUT_SECONDS` | 转发超时。分析、问股、选股、回测默认更长 |

DSA 读取的密钥和数据源（写在同一个 `.env`，留空则对应能力失败并给出原因）：

`DSA_INTERNAL_TOKEN`、`SCHEDULE_ENABLED`、`SCHEDULE_TIME`、`SCHEDULE_RUN_IMMEDIATELY`、`TRADING_DAY_CHECK_ENABLED`、`MARKET_REVIEW_REGION`、`STOCK_LIST`、`SCREENING_ENABLED`、`OPENAI_API_KEY`、`OPENAI_BASE_URL`、`OPENAI_MODEL`、`GEMINI_API_KEY`、`ANTHROPIC_API_KEY`、`AIHUBMIX_KEY`、`ANSPIRE_API_KEYS`、`TUSHARE_TOKEN`、`TICKFLOW_API_KEY`、`EFINANCE_PRIORITY`、`TICKFLOW_PRIORITY`、`SERPAPI_API_KEYS`、`TAVILY_API_KEYS`、`BOCHA_API_KEYS`、`BRAVE_API_KEYS`、`MINIMAX_API_KEYS`、`SEARXNG_BASE_URLS`、`WECHAT_WEBHOOK_URL`、`FEISHU_WEBHOOK_URL`、`TELEGRAM_BOT_TOKEN`、`TELEGRAM_CHAT_ID`、`DISCORD_WEBHOOK_URL`、`SLACK_BOT_TOKEN`、`SLACK_CHANNEL_ID`、`EMAIL_SENDER`、`EMAIL_PASSWORD`、`ETF_ROTATION_MODE`、`ETF_ROTATION_LOOKBACKS`、`ETF_ROTATION_BUCKETS`、`ETF_ROTATION_REBALANCE`、`ETF_ROTATION_TOP_N`、`ETF_ROTATION_WEIGHTING`、`ETF_ROTATION_POOL`、`ETF_ROTATION_SAFE_ASSET`。

sidecar 启动时，如果 `OPENAI_API_KEY` 为空且 TSP 已配置 `AI_API_KEY`，会借用 `AI_API_KEY` / `AI_BASE_URL` / `AI_MODEL`。`TICKFLOW_API_KEY` 两边同名，直接共用。

页面里的「生成研报」默认 `notify=false`，避免试点时把消息打进群。定时任务和「立即跑一轮」仍按 DSA 自己的通知配置发送。

## 功能落在哪里

| DSA 能力 | TSP 位置 |
| --- | --- |
| AI 决策仪表盘 | 决策 → 决策仪表盘 |
| 个股 LLM 报告、分享图 | 决策 → 个股研报；个股预览底部有入口 |
| 实时新闻 / 情报源 | 决策 → 情报。TSP 热门事件采集在令牌配好后写入同一情报库 |
| A 股、港股、美股、日股、韩股、台股、ETF | 决策 → 多市场 |
| 规则选股 | 决策 → 多市场选股 |
| ETF 双动量轮动 | 决策 → ETF 轮动 |
| Agent 问股 | 决策 → 问股 |
| 机器人斜杠命令 | 决策 → 机器人 |
| 定时运行与多渠道通知 | 决策 → 定时推送 |
| 分析预警 | 决策 → 决策预警 |
| 决策信号复盘 | 决策 → 决策信号 |
| 组合风险 | 决策 → 持仓风险 |
| 历史建议回测 | 决策 → 决策回测 |
| 图片 / CSV / 剪贴板导入 | 决策 → 智能导入 |
| 用量与环境变量说明 | 决策 → 用量配置 |

自选页工具栏的「决策研报」打开当前列表第一只股票的研报。

## 重叠时的取舍

- 看板、个股分析、策略选股、回测、监控中心、复盘推送、持仓提醒、模拟盘、AI 助手都保留原实现。
- 个股分析继续做关键价位和四维流式说明。DSA 的买卖点位报告不并进那条计算链路，避免两套分数混在一个接口里。
- 策略页仍是全 A 的 Polars 选股。DSA 选股是另一套规则引擎，只出现在决策工作台。
- 回测页仍做 T+1、费用和滑点。决策回测只评估已经生成的 AI 建议。
- 监控和复盘继续用 TSP 设置里的飞书、企微、邮件。DSA 的定时报告使用上面的 Webhook 环境变量，两套渠道互不改写。价位提醒只用资讯采集已经配置的钉钉机器人，不写入监控规则。
- AI 助手继续操作因子、策略和回测。问股只对话 DSA Agent。
- 飞书、钉钉等平台长连接由 sidecar 进程持有。面板里的机器人页执行同一套命令，并调用相同的 HTTP API。

## 还没接上的部分

- DSA 的 Web / 桌面皮肤不会作为第二个产品出现。
- 上游测试、评测集和文档配图没有放进快照。升级时按 `VENDOR.md` 里的提交重新同步；逐步流程（选定 commit → 同步 → 四处钉 → 重建 → 钩子矩阵 → 推送/health → changelog）见 [dsa-upgrade.md](./dsa-upgrade.md)，本仓不跟随上游滚动更新。
- 决策信号在 `ADMIN_AUTH_ENABLED=true` 时还要上游登录态。配置 `DSA_PASSWORD` 后转发层会自动登录并在会话过期前刷新；未配置时仍只转发 `DSA_UPSTREAM_COOKIE`。
- 只跑 `scripts/dsa.sh` 创建的 Python 虚拟环境时，系统里若没有 `wkhtmltoimage` 和中文字体，分享图会在页面上提示失败。Docker 镜像已经带上这两个依赖。
- AlphaSift、AlphaEvo 是 DSA 文档提到的相关项目，不属于这次快照。
