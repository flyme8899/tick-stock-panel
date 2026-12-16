# 硬分叉治理与扩展边界指南

> 本仓 `flyme8899/tick-stock-panel` 是 `shy3130/tick-stock-panel` 的**硬分叉**，
> 不是跟随上游滚动的镜像。本文约定哪些能改、哪些只能移植、怎么验。
> **仅供研究，不构成投资建议；执行须人工确认。红涨绿跌。**

## 1. 定位：硬分叉，禁止整仓合并

- 上游 `shy3130/tick-stock-panel` 只作为**想法与修 bug 的来源**；本仓有自己的
  权限边界、数据口径、测试与产品节奏。
- **禁止整仓合并**上游 `main` / release 分支（含 GitHub「Sync fork」、合并
  upstream 分支、批量 cherry-pick 一整串提交）。整仓合并会把本仓的
  权限、审计与口径回退到上游假设，且冲突无法逐条审阅。
- 上游值得要的改动，一律走**单项移植**：一次只取一个上游 commit / PR 的
  一件事，在本仓重写或最小移植，并带本仓测试；PR 描述写清上游链接、commit
  SHA、以及为什么不是整仓合并。
- 不做自动跟随上游的定时升级、不接 vendored 自动滚动更新、不把上游 `HEAD`
  写进任何钉值（钉值只能是 40 位小写 commit，见 `docs/dsa-upgrade.md`）。

## 2. 扩展边界：先扩展点，后改核心

| 区域 | 定位 | 规则 |
|---|---|---|
| `backend/app/custom/` | 本仓后端扩展 | 新集成、路由、启动钩子优先放这里；通过 `app.extensions` 注册，不反向依赖核心 API 层 |
| `frontend/src/custom/` | 本仓前端扩展 | 新页面 / 局部 UI 走扩展注册与插槽，不复制核心页面另起一套 |
| `vendor/daily_stock_analysis/` | 冻结的上游 DSA 快照 | **只读快照**：禁止改其中文件来实现 TSP 行为；升级只换快照与四处钉，流程见 `docs/dsa-upgrade.md` |

分层原则（详见 `docs/secondary-development.md`）：

1. 能用 L1（配置 / 策略 / 扩展数据）解决的不写代码；
2. 能用 L2（扩展注册 / 插槽）解决的不改核心；
3. 必须改核心（L3）时，缩小范围、先补失败测试、PR 里写明理由与回滚路径；
4. 不复制整页 / 整服务 / 整引擎来「避开冲突」——它会把显式冲突变成长期隐式分叉。

### 2.1 DSA sidecar 只读挂载契约

`dsa_bootstrap.py` 在 sidecar 启动时装六个钩子，容器里 `/opt/tsp/` 只有
compose **显式只读挂载**（`:ro`）进去的文件。新增或改名钩子必须同步补
`docker-compose.yml` 的挂载，否则容器走「未找到」分支（显式跳过，不是成功）。

必须成对保持的清单：

- 六个钩子 `quant_evidence.py` / `news_bridge.py` / `etf_job.py` /
  `fund_flow_bridge.py` / `analysis_bridge.py` / `json_finite.py` → `/opt/tsp/`；
- `quant_evidence.yaml` 单文件只读挂载 ↔ `TSP_QUANT_EVIDENCE_FILE=/opt/tsp/quant_evidence.yaml`；
- `dsa_bootstrap.py` 单文件只读挂载 ↔ `entrypoint: ["python", "/opt/tsp/dsa_bootstrap.py"]`；
- `ENV_FILE` ↔ `./.env:/app/config/.env`（可写单文件挂载，不能加 `:ro`）；
- `INDUSTRY_MAP_FILES` ↔ `ext_hy_ths` 只读挂载目录（`.../part.parquet` 在目录内）；
- `TSP_NEWS_BASE_URL` ↔ compose 内网 `app` 服务端口 `3018`。

## 3. `quant_evidence.yaml` 校验

出厂证据文件 `backend/app/custom/dsa/quant_evidence.yaml` 是 DSA 技能提示的
数据源，数值改动必须来自可复现的回测（附笔记），不能手改凑结论。

离线确定性校验（只读 YAML、零回测、退出码 0/1）：

```bash
python scripts/check_quant_evidence.py            # 校验仓内出厂文件
python scripts/check_quant_evidence.py --json     # 机器可读输出
python scripts/check_quant_evidence.py path/to.yaml
```

若系统 Python 没装 PyYAML，用仓库后端虚拟环境的 Python 执行，例如
`backend/.venv/Scripts/python scripts/check_quant_evidence.py`（或 Linux/macOS
下的 `backend/.venv/bin/python`）。

校验规则：每个 skill 的 `matched` / `returns` / `sample_sizes` 非空且等长；
任一 `sample_sizes < 100` 不得带非空 `guidance`；`verdict` 必须在允许集合；
`_meta.as_of` 等于 `_meta.period` 右端；显式 `_meta.expires_on` 不超过
`as_of + 180` 天；`universe` 为正整数、`env_label` 非空、
`l5_entry_exit_status` ∈ `{pending, pinned}`。CI 由
`backend/tests/test_dsa_quant_evidence_schema.py` 自动校验出厂文件。

## 4. 单项移植与升级检查清单

开 PR 前按顺序跑（全绿才算完成；失败先查根因，不改测试凑绿）：

```bash
python scripts/check_quant_evidence.py
python scripts/dsa_upgrade_check.py --check
cd backend && uv run pytest tests/test_architecture_boundaries.py \
  tests/test_dsa_upgrade_compose.py tests/test_dsa_quant_evidence_schema.py \
  tests/test_dsa_quant_evidence.py tests/test_dsa_quant_evidence_expiry.py \
  tests/test_dsa_ledger_audit.py -q
cd backend && uv run pytest tests -q
cd mcp-server && uv sync --frozen && uv run --with pytest pytest tests -q
```

- [ ] 上游改动只取一件事，PR 里写清上游链接与 commit；没有整仓合并。
- [ ] 未改 `vendor/daily_stock_analysis/` 来实现产品行为；四处钉仍一致。
- [ ] 新钩子 / 新 env 已补只读挂载与配对，`scripts/dsa_upgrade_check.py --check` 为 0。
- [ ] 证据 / 阈值改动有回测来源与样本量说明，`check_quant_evidence.py` 为 0。
- [ ] 架构守卫（`backend/tests/test_architecture_boundaries.py`）与全量后端 / 前端 CI 全绿。
- [ ] 涉及 MCP 工具边界时补离线契约测试（`mcp-server/tests/test_server_contract.py`）。

---

*仅供研究，不构成投资建议；执行须人工确认。红涨绿跌。*
