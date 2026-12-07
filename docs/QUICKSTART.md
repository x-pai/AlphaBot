# AlphaBot 快速体验指南

> Phase 0～6 已实现并测试通过后，按以下步骤本地体验。

---

## 一、环境准备

### 1. 后端（backend）

```bash
cd backend
python -m venv venv
source venv/bin/activate   # Windows: venv\Scripts\activate
pip install -r requirements.txt
```

### 2. 配置 .env

在 `backend/.env` 中至少配置：

- **数据库**：`DATABASE_URL=sqlite:///./stock_assistant.db`（默认即可）
- **LLM**：`LLM_MODEL`、`LLM_API_KEY`、`LLM_API_BASE`（见 `backend/.env.example`）
- **数据源**：`DEFAULT_DATA_SOURCE=akshare`（无需 key）或 alphavantage/tushare 并填写对应 key
- **市场主页**：默认无需配置：腾讯报价、板块目录（只取概念板块，成分股不少于 10 只，并按后端过滤规则剔除风格/事件类概念）、成分股和板块日线，以及东方财富股票池和强势股榜；板块资金流、异动池和趋势推荐跟随板块目录来源（腾讯板块时：资金流取腾讯官方板块主力资金流；异动池取全市场涨幅 ≥7% 的股票，所属板块按当日异动密度排序，不提供异动原因文本；趋势推荐为规则计算：20 日、5 日均上涨且 5 日主力净流入为正的板块，按 20 日涨幅取前 10，描述中注明“规则计算”），成交额、人气和大面榜沿用同花顺。板块与个股题材经过两层过滤：第一层按类别的结构规则剔除非题材标签与 ST 股票，第二层用同花顺涨停原因判断题材是否活跃；股票池（雁阵图、主线等）的题材为股票所属的腾讯概念，按同花顺涨停原因排先后，规则与参数集中在 `backend/app/config/market_filter.json`，说明见 [市场过滤](../backend/docs/MARKET_FILTER.md)。需要覆盖时用 `MARKET_DATA_BINDINGS` 按数据集绑定；板块目录、成分股和板块日线（universe/members/plate_index）最终解析必须同源。已有部署中原有的整组腾讯绑定仍然有效，可保留也可清空。修改后重启后端所有 worker 并刷新前端页面；登录后通过 `/api/v1/market/source-info` 检查实际绑定。缓存按来源隔离，无需手动清空。XGB 数据源已移除，`DEFAULT_MARKET_DATA_SOURCE=xgb` 会在启动时报错。
- **通达信配置**：设置 `DEFAULT_MARKET_DATA_SOURCE=tdxaidata` 并清空 `MARKET_DATA_BINDINGS` 全量切换，安装 `backend/requirements.txt` 并在本地私密配置提供 `TDXAIDATA_TOKEN`。接口口径、缺失能力、Docker 部署和验收方法见 [接入说明](../backend/docs/TDXAIDATA.md)。
- **情绪专题**：配置 `TDX_API_BASE_URL`（及可选 `TDX_TIMEOUT`）获取市场日线；涨跌停池与资金数据由 AKShare 同步，网络需要代理时配置 `AKSHARE_USE_PROXY=True` 与 `AKSHARE_PROXY_URL`
- **世界杯专题**：默认使用 Polymarket 与 ESPN 赛程；按需配置 `WORLDCUP_POLYMARKET_*`、`WORLDCUP_SCHEDULE_*`，需要赔率或赛程增强时再启用 `WORLDCUP_ODDS_API_*`、`WORLDCUP_API_FOOTBALL_*`
- **时区**：`APP_TIMEZONE=Asia/Shanghai`（统一默认时区，影响系统定时任务、日志时间、自动化任务默认值）

在 `frontend/.env.local` 中至少配置：

- `NEXT_PUBLIC_APP_CIPHER_KEY_MATERIAL`：与后端 `APP_CIPHER_KEY_MATERIAL` 使用同一个值。

可选：联网搜索需 `SEARCH_API_ENABLED=True`、`SEARCH_ENGINE=serpapi`、`SERPAPI_API_KEY`。

股票池、板块目录/成分/日线、异动、资金流和趋势推荐刷新失败时，市场页会提示受影响的数据。已有同来源、同交易日缓存时保留旧数据并显示最后成功更新时间；没有缓存时明确显示不可用，不将故障写成正常空列表。旧缓存刷新失败后，后续读取间隔至少 30 秒再重试，成功后清除提示；不会自动混用其他来源或其他交易日。通达信模式仍保持严格报错。更新后需刷新页面，浏览器缓存版本已调整以避免复用旧结果。

### 3. 初始化数据库与默认用户

```bash
cd backend
# 若项目提供 init 脚本（如 app/cli 或 init_db）
python -m app.cli.init_db   # 或按项目实际命令创建库表、默认管理员
```

若没有单独 init 命令，直接启动后端会在首次启动时建表；默认账户见项目根 README（如 admin/admin123）。

### 4. 配置市场策略（上线前）

市场主页的评分权重由 `backend/data/strategy/private.defaults.json` 提供，该文件不会入库。首次部署生成的权重均为 `0`，上线前请写入真实权重；详见 [策略配置说明](../backend/data/strategy/README.md)。

---

## 二、启动服务

### 方式 A：前后端分离（推荐）

**终端 1 - 后端**

```bash
cd backend
source venv/bin/activate
python run.py
# 或: uvicorn app.main:app --reload --port 8000
```

**终端 2 - 前端**

```bash
cd frontend
npm install
npm run dev
```

- 前端：http://localhost:3000  
- 后端 API 文档：http://localhost:8000/api/v1/docs  

### 方式 B：Docker 一键

```bash
./deploy.sh   # 或 deploy.ps1（Windows）
```

---

## 三、体验「个人投资助理」核心流程

1. **登录**  
   使用默认或已创建账号登录前端（如 admin/admin123）。

2. **打开智能助手**  
   在首页点击「智能助手」进入对话界面。

3. **对话查询与委托**  
   - 问：「我现在的持仓怎么样？」→ 应调用 `get_my_positions` 并展示持仓与盈亏。  
   - 说：「帮我看看我今天有哪些委托」→ 应调用 `get_orders`。  
   - 说：「以 180 美元限价买入 AAPL 100 股」→ 应调用 `place_order` 并返回委托结果。

4. **预警**  
   - 说：「AAPL 跌超 5% 提醒我」→ 创建预警。  
   - 问：「我有哪些预警？」→ 列出规则。  
   - （等待定时任务触发或手动触发后）在会话内看到「您有一条新预警：...」。

5. **记忆与体检**  
   - 说：「我偏好保守」或「保存：我偏好保守」→ 写入长期记忆。  
   - 再问：「给我一些投资建议」→ 回答中应体现保守倾向。  
   - 问：「帮我体检一下我的组合」→ 调用 `get_portfolio_health` 展示体检结果。

---

## 四、通过 MCP 在 Cursor / Claude Desktop 中体验

1. **安装 MCP 依赖**  
   `pip install fastmcp`（若 backend 已装全量依赖通常已包含）。

2. **启动 MCP Server**（在 backend 目录下）  
   ```bash
   cd backend
   export MCP_USER_ID=1   # 对应用户 ID，确保该用户在 DB 中存在
   python -m app.mcp_server
   ```
   或：`uv run --with fastmcp python -m app.mcp_server`

3. **在 Cursor / Claude Desktop 中配置 AlphaBot MCP**  
   将上述 MCP Server 以 stdio 或 streamable-http 方式接入，即可在对话中调用 `get_my_positions`、`get_orders`、`place_order`、`get_portfolio_health` 等工具。

---

## 五、跑一遍自动化测试（可选）

```bash
cd backend
python -m pytest app/tests/test_phase0_config_llm.py \
  app/tests/test_phase2_alert.py app/tests/test_phase3_memory.py \
  app/tests/test_phase5_registries.py \
  app/tests/test_phase6_services.py -v
```

单 Phase：`python -m pytest app/tests/test_phase5_registries.py -v`  
详见 [TESTING.md](./TESTING.md)。

---

## 六、常见问题

- **401 / 未登录**：先在前端登录或用 API 获取 Token，请求头带 `Authorization: Bearer <token>`。  
- **MCP 报错「用户不存在」**：检查 `MCP_USER_ID` 与数据库中 `user.id` 一致，或先通过前端注册/创建对应用户。  
- **Agent 不调工具**：确认 LLM 配置正确、未禁用对应工具（`ENABLED_AGENT_TOOLS` 为空表示全部启用）。  
- **数据源报错**：AKShare 无需 key；Alpha Vantage / Tushare 需在 `.env` 中配置有效 key。

---

## 七、检阅与可选优化建议

架构已按 ROADMAP 实现并测试，以下为可选增强，非必须：

| 类型 | 建议 | 说明 |
|------|------|------|
| 文档 | 根目录 README 增加「个人投资助理」与 QUICKSTART 链接 | 新用户可快速从「股票分析」过渡到「持仓/预警/记忆」体验 |
| 文档 | 保留 `backend/README.md` 中的 LLM_* 与 ENABLED_AGENT_TOOLS 说明 | 与 Phase 0/5 一致，便于切换模型与工具 |
| 体验 | 首次登录后引导一句示例（如「试试说：我现在的持仓怎么样」） | 降低冷启动门槛 |
| 运维 | 生产环境将 `CORS_ORIGINS` 中的 `"*"` 改为具体前端域名 | 安全最佳实践 |
| 可选 | 提供 `.env.example`（不含真实 key） | 便于克隆后快速配置 |

当前实现已满足 ROADMAP 验收（M0～M6），可按 QUICKSTART 直接体验与迭代。
