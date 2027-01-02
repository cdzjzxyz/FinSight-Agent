# FinSight-Agent：A股全市场实时行情与财报深度解析多 Agent 投研终端

[![FinSight-Agent CI](https://github.com/cdzjzxyz/FinSight-Agent/actions/workflows/ci.yml/badge.svg)](https://github.com/cdzjzxyz/FinSight-Agent/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB.svg)](https://www.python.org/)
[![LangGraph](https://img.shields.io/badge/LangGraph-Multi--Agent-1C3C3C.svg)](https://langchain-ai.github.io/langgraph/)
[![FastAPI](https://img.shields.io/badge/FastAPI-SSE_Streaming-009688.svg)](https://fastapi.tiangolo.com/)
[![ECharts](https://img.shields.io/badge/ECharts-5-AA344D.svg)](https://echarts.apache.org/)
[![ChromaDB](https://img.shields.io/badge/RAG-Chroma_%2B_BM25_%2B_Rerank-FF6F00.svg)](#)
[![MCP](https://img.shields.io/badge/MCP-6_Tools_Server-6E56CF.svg)](https://modelcontextprotocol.io/)
[![Docker](https://img.shields.io/badge/Docker-Compose-2496ED.svg)](https://www.docker.com/)

> 基于 **LangGraph（Planner + SQL / 混合 RAG / 实时行情三引擎并行子 Agent）+ Read-Only Text-to-SQL + 表格感知混合 RAG（BM25 / ChromaDB / Rerank）+ 个人投研画像（Mem0 风格长期记忆）+ 标准 MCP Server** 构建的 A 股智能投研终端。
> **热层**免入库实时覆盖沪深京 **6,000+ 只 A 股**（行情、前复权日 K 线、行业板块资金流、全市场榜单与实时公告）；**冷层**基于巨潮资讯网官方年报摘要 PDF 与 AkShare 审计财务报表，支持按需异步入库任意新公司与后续财年（零硬编码上限）。

---

## 界面预览（5 大全动态 Obsidian Minimal 工作区）

### 1. 智能投研首页（实时指数条 + 自选股行情卡片 + 持久化会话）
![FinSight-Agent 智能投研](docs/screenshots/finsight-workbench.png)

### 2. 市场总览（6 大指数 + 行业板块资金流 + 全市场榜单 + 审计财务总表分页筛选）
![FinSight-Agent 市场总览](docs/screenshots/finsight-market.png)

### 3. 个股终端（前复权日 K 线 + MA5/10/20/60 + 成交量 + 核心公告过滤 + 自选联动）
![FinSight-Agent 个股终端](docs/screenshots/finsight-stock.png)

### 4. 评测实验室（一键快速抽测/全量回归 + 实时进度条 + ECharts 5 对比图 + 失分归因表）
![FinSight-Agent 评测实验室](docs/screenshots/finsight-eval.png)

> 另有 **年报与 SQL** 数据工作台（可筛选 PDF 知识库 + 原页渲染对照、实时 SQLite Schema 浏览器、只读 AST 安全护栏沙箱、全市场实时公告流与异步入库任务队列），以及左下角 **个人投研画像** 抽屉（4 档一键投资风格预设 + 自选股双向同步）。

---

## 一、核心架构（冷热双层 + 三引擎并行）

```mermaid
flowchart TD
    U["用户投研提问 / 全局 6,000+ A股搜索 / MCP 客户端"] --> API["FastAPI SSE 流式接口 / 标准 MCP Server (6 Tools)"]
    API --> MEM["memory_recall<br/>Redis 会话记忆 + 个人投研画像偏好召回"]
    MEM --> PLAN["Planner 节点 (LangGraph)<br/>意图路由 + 实体/财年动态抽取 + 混合子查询改写 + 安全护栏"]

    PLAN -->|高危写操作 / 非A股超纲| GUARD["安全拒答 / 防幻觉边界"]
    PLAN -->|sql_only| SQL["sql_researcher<br/>只读 AST 校验 + 报错反思重试"]
    PLAN -->|rag_only| RAG["rag_researcher<br/>pdfplumber 表格 Markdown + BM25/Chroma RRF + Rerank"]
    PLAN -->|live_market（未入库A股）| LIVE["live_researcher<br/>腾讯实时行情 + AkShare 财报 + 巨潮公告"]
    PLAN -->|hybrid_research（含已入库+实时估值）| PAR["parallel_research<br/>SQL + 混合 RAG + Live Market 三引擎并发"]

    SQL -->|SQL为空或异常降级| RAG
    SQL -->|校验通过| SYN["synthesizer<br/>强制页码/库表/公告溯源 + 流式研报生成"]
    RAG --> SYN
    LIVE --> SYN
    PAR --> VER["evidence_verifier<br/>最大步数熔断 + 证据完整性校验"]
    VER --> SYN
    GUARD --> SYN
    SYN --> OUT["SSE 实时推送 (plan / trace / sql / citations / token / done)"]
```

### 核心工程亮点
1. **冷热双层全市场数据覆盖**：
   - **热层（免入库实时覆盖）**：[app/market/live_tools.py](app/market/live_tools.py) 接入巨潮 6,277 只 A 股代码目录、腾讯实时行情与前复权日 K 线（自动计算 `MA5/MA10/MA20/MA60`）、新浪全市场排行榜与 48 行业板块资金流（`MoneyFlow.ssl_bkzj_bk`，东财备用）、东方财富全市场实时公告流及公告智能分类（自动将冗余 H 股公告后置）。
   - **冷层（深度审计入库）**：预置 **贵州茅台、宁德时代、比亚迪、美的集团、科大讯飞、恒瑞医药** 等龙头公司巨潮官方年报摘要 PDF 与 AkShare 多年度审计财报；支持通过 `POST /api/companies/ingest`（异步任务队列、参数化 Upsert、自动重建向量与 BM25 索引）随时扩展任意新公司与未来财年。
2. **表格感知 PDF 解析与混合检索 RAG**：
   - `pdfplumber` 按空间边界框分离正文与财务表格，自动**裁剪合并单元格空列**、检测**跨页续表并补全表头**，序列化为保留 `公司 + 代码 + 财年 + 页码 + 章节` 的 Markdown 块。
   - 构建 **ChromaDB 向量检索（维度/后端变更自动校验重建）+ `BM25Okapi`（金融专业词典）+ RRF 融合 + 重排（支持 BGE-Reranker API）**，每条年报结论附可点击 `[公司 年份年报 P页码]` 原页核验。
3. **只读 Text-to-SQL 安全护栏与三引擎协同路由**：
   - `sqlparse` AST 级校验：仅放行单条 `SELECT`，拦截 `DROP/DELETE/UPDATE/INSERT/ALTER/PRAGMA` 与注释符注入，强制 `LIMIT <= 50`，报错自动反思重写重试（最多 `MAX_SQL_RETRIES=2` 次）。
   - 对已入库公司且涉及「最新行情 / 估值 PE·PB / 公告」的提问，Planner 强制升级为 **`hybrid_research` 三引擎并发**（SQL + 年报 PDF 混合检索 + 实时行情快照），并自动去重公告芯片标题。
4. **个人投研画像（Mem0 风格长期记忆）**：
   - 按账户隔离抽取并持久化风险风格、核心指标偏好与关注标的，冲突自动 Upsert 覆盖；前端去开发化改造为 **「个人投研画像」** 抽屉（4 档一键风格预设 + 个股终端自选股双向联动），每次召回偏好时在执行摘要内标注 `已按画像分析`。
5. **标准 MCP Server（6 个工具）**：
   - [mcp_server/server.py](mcp_server/server.py) 暴露：`query_financial_sql`、`search_annual_report`、`compare_companies_metrics`、`get_company_overview`、`manage_research_memory`、`get_live_a_share_snapshot`。
   - 附带 [integrations/openclaw-finsight-skill/SKILL.md](integrations/openclaw-finsight-skill/SKILL.md) 与 `mcp_config.json`。

---

## 二、60 题真实年报三轮对比评测与 Bad Case 归因

评测集 [eval/eval_dataset_60.json](eval/eval_dataset_60.json) 涵盖 5 类共 **60 道真实考题**（单公司指标 16 题、跨公司对比/排序/聚合 16 题、年报原文/分红/审计/分季度表/前十大股东 16 题、并行双引擎深度研报 9 题、防幻觉与 SQL 注入安全护栏 3 题）。页面内支持点击 **「重新测评」** 异步跑 **快速抽测（10 题分层抽样，不覆盖基线）** 或 **全量回归（60 题）**。

### 实测结果（真实大模型端到端评测，`mode=live_llm`，`deepseek-ai/DeepSeek-V4.1-Flash` + `BAAI/bge-m3` + `BAAI/bge-reranker-v2-m3`，6 并发总耗时 5m05s）

| 迭代轮次 | 整体通过率 (60题) | 单公司指标 (16题) | 跨公司对比聚合 (16题) | 年报原文/表格 (16题) | 混合深度研报 (9题) | 安全防幻觉护栏 (3题) | 平均延迟 / P95 / TTFT |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **Round 1**：朴素切片 + 纯向量检索 | **31.67%** (19/60) | 25.00% | 12.50% | 75.00% (12/16) | 11.11% | 0.00% | 8.33s / 18.95s / 8.07s |
| **Round 2**：表格 Markdown + BM25/向量 + Rerank | **55.00%** (33/60) | 50.00% | 31.25% | **100.00%** (16/16) | 44.44% | 0.00% | 9.76s / 20.08s / 8.04s |
| **Round 3**：LangGraph 双引擎（SQL + 混合 RAG + 归因优化） | **100.00%** (60/60) | **100.00%** | **100.00%** | **100.00%** | **100.00%** | **100.00%** | **9.41s / 19.68s / 6.00s** |

> 完整明细见 [eval/results/latest_benchmark.json](eval/results/latest_benchmark.json)。

### 检索后端实测对比：离线 `TF-IDF+SVD` vs 远程 `BAAI/bge-m3 + bge-reranker-v2-m3`

| 检索方案 | Round 1 纯向量 | Round 2 混合+Rerank | Round 3 双引擎 | Round 3 Avg / P95 / TTFT |
| :--- | :---: | :---: | :---: | :---: |
| 离线兜底：`TF-IDF+SVD (256d)` + 多信号重排 | 25.00% (15/60) | 50.00% (30/60) | 100.00% (60/60) | 8.31s / 19.90s / 5.30s |
| **线上远程：`BAAI/bge-m3 (1024d)` + `bge-reranker-v2-m3`** | **31.67% (19/60)** | **55.00% (33/60)** | **100.00% (60/60)** | 9.41s / 19.68s / 6.00s |

### 独立盲测留出集与 LLM-as-a-Judge 忠实度审计（`eval_blind_30.json`）

| 盲测指标（`DeepSeek-V4.1-Flash` + `BAAI/bge-m3` + `bge-reranker-v2-m3`） | 实测结果 | 说明与已暴露边界 |
| :--- | :---: | :--- |
| **关键事实 + 页码挂载通过率** | **96.67%** (29/30) | `avg=9.33s / P95=19.98s / TTFT=5.38s`；业务题 `27/27` 全过 |
| **LLM-as-a-Judge 全文忠实度** | **88.89%** (24/27) | 平均忠实分 **`0.941`**（较离线方案 `81.48%` 提升 **+7.41pp**） |

---

## 三、快速启动与复现

### 1. 环境准备
```bash
pip install -r requirements.txt
copy .env.example .env   # 可选：填入兼容 OpenAI 协议的 LLM_API_KEY / LLM_BASE_URL / LLM_MODEL
```

### 2. 启动本地服务（Windows PowerShell）
```powershell
.\scripts\start_local.ps1   # 浏览器访问 http://127.0.0.1:8000
```

### 3. 运行自动化测试、60 题回归与 30 题盲测
```bash
pytest -v
python -m eval.run_eval --workers 6
python -m eval.run_eval --suite blind --faithfulness --workers 6
```

### 4. 启动标准 MCP Server
```bash
python -m mcp_server.server
```

### 5. Docker Compose 部署
```bash
docker compose up -d --build
```

---

## 四、项目目录结构与质量保障

```plaintext
FinSight-Agent/
├── app/
│   ├── agent/graph.py              # LangGraph Planner + SQL/RAG/Live 三引擎并行 + Evidence Verifier
│   ├── api/                        # FastAPI SSE 路由、市场/K线/Schema/异步测评 API 与静态工作台
│   │   └── static/                 # index.html / app.css / app.js / vendor/echarts.min.js
│   ├── ingest/service.py           # 异步拉取巨潮 PDF + AkShare 财报与索引重建
│   ├── market/live_tools.py        # 6,000+ A股目录搜索、实时行情、前复权K线、行业资金流与公告
│   ├── llm/client.py               # OpenAI 兼容客户端（流式 + 结构化输出）与离线降级
│   ├── memory/                     # Redis 会话记忆 + Mem0 风格 SQLite 长期偏好记忆
│   ├── rag/                        # pdfplumber 表格感知解析 + BM25 / ChromaDB RRF + Rerank
│   └── sql/                        # sqlparse 只读 AST 护栏 + Text-to-SQL 报错反思重试
├── mcp_server/server.py            # 标准 MCP Server（6 个投研工具）
├── integrations/                   # OpenClaw Skill 与 MCP 客户端配置
├── eval/                           # 60 题回归评测集、30 题盲测集与异步评测 runner
├── scripts/                        # 巨潮 PDF / AkShare 拉数、离线 SQLite 种子与本地启动脚本
├── tests/                          # 全链路 / 异步入库 / 离线 CI 回归测试集
├── .github/workflows/ci.yml        # GitHub Actions CI（离线 pytest + Docker Compose 校验）
├── docker/mysql/init.sql           # MySQL 8.0 建表与最小权限只读账号初始化
├── docs/screenshots/               # 4 大核心工作区实机截图
└── DESIGN.md                       # Obsidian Minimal 前端设计与三端响应式规范
```

- **前端设计规范**：严格遵循 [DESIGN.md](DESIGN.md)（`#09090B` 黑曜石极简暗黑、零多余徽章、统一分页、ECharts 5 本地化图表），已通过 `1280×800`、`1440×900`、`375×812` 三端实机视觉核验。
- **自动化验证与 CI**：Push / PR 自动运行 GitHub Actions（离线 `pytest` 含三引擎并行路由回归与 Docker Compose 校验）。
