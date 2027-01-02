# FinSight-Agent：A股财报深度解析与多 Agent 智能投研系统

[![FinSight-Agent CI](https://github.com/cdzjzxyz/FinSight-Agent/actions/workflows/ci.yml/badge.svg)](https://github.com/cdzjzxyz/FinSight-Agent/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB.svg)](https://www.python.org/)
[![LangGraph](https://img.shields.io/badge/LangGraph-Multi--Agent-1C3C3C.svg)](https://langchain-ai.github.io/langgraph/)
[![FastAPI](https://img.shields.io/badge/FastAPI-SSE_Streaming-009688.svg)](https://fastapi.tiangolo.com/)
[![ChromaDB](https://img.shields.io/badge/RAG-Chroma_%2B_BM25_%2B_Rerank-FF6F00.svg)](#)
[![MCP](https://img.shields.io/badge/MCP-Standard_Server-6E56CF.svg)](https://modelcontextprotocol.io/)
[![Docker](https://img.shields.io/badge/Docker-Compose-2496ED.svg)](https://www.docker.com/)

> 基于 **LangGraph（Planner + 并行子 Agent）+ Read-Only Text-to-SQL + 表格感知混合 RAG（BM25 / ChromaDB / Rerank）+ Mem0 风格长期记忆 + 标准 MCP Server** 构建的 A 股基本面智能投研系统。
> 预置数据源源自 **巨潮资讯网（CNINFO）官方 2024–2025 年度报告摘要 PDF（12 份）** 与 **AkShare 2022–2025 真实审计财务报表**，同时支持基于数据库动态元数据注册表按需入库任意 A 股新公司与后续财年（零硬编码上限），附带一键拉数、60 题三轮对比评测脚本与自动化测试集，开箱可复现。

---

## 界面预览

![FinSight-Agent 智能投研工作台](docs/screenshots/finsight-workbench.png)

> Obsidian Minimal 极简暗色工作台：展示 LangGraph 双引擎并行执行（只读 SQL 财务表 + 年报页码溯源 `[科大讯飞 2025年报 P2]`）与 SSE 流式透视。

---

## 一、核心架构（借鉴 DeerFlow + Vibe-Trading 工程范式）

```mermaid
flowchart TD
    U["用户投研提问 / OpenClaw MCP 客户端"] --> API["FastAPI SSE 流式接口 / 标准 MCP Server"]
    API --> MEM["memory_recall<br/>Redis 会话记忆 + Mem0 风格长期偏好召回"]
    MEM --> PLAN["Planner 节点 (LangGraph)<br/>意图路由 + 实体/年份抽取 + 混合子查询改写 + 安全护栏"]

    PLAN -->|高危写操作 / 未覆盖标的| GUARD["安全拒答 / 防幻觉边界"]
    PLAN -->|sql_only| SQL["sql_researcher<br/>只读 AST 校验 + 报错反思重试"]
    PLAN -->|rag_only| RAG["rag_researcher<br/>pdfplumber 表格 Markdown + BM25/Chroma RRF + Rerank"]
    PLAN -->|hybrid_research| PAR["parallel_research<br/>SQL 与 RAG 子 Agent 并行执行"]

    SQL -->|SQL为空或异常降级| RAG
    SQL -->|校验通过| SYN["synthesizer<br/>强制页码/库表溯源 + 结构化研报生成"]
    RAG --> SYN
    PAR --> VER["evidence_verifier<br/>最大步数熔断 + 证据完整性校验"]
    VER --> SYN
    GUARD --> SYN
    SYN --> OUT["SSE 实时推送 (plan / trace / sql / citations / token / done)"]
```

### 核心工程亮点
1. **真实 A 股官方数据源（零造假）**：
   - 通过 [scripts/fetch_real_data.py](scripts/fetch_real_data.py) 一键拉取 **贵州茅台（600519）、宁德时代（300750）、比亚迪（002594）、美的集团（000333）、科大讯飞（002230）、恒瑞医药（600276）** 6 家龙头企业 **2024–2025 年官方巨潮年报摘要 PDF（12 份）** 及 **2022–2025 年 24 条年度审计财务指标**。
   - 自动构建本地 SQLite 只读库与 Docker MySQL 8.0 初始化脚本（[docker/mysql/init.sql](docker/mysql/init.sql)，配置最小权限只读账号 `finsight_ro`）。
2. **表格感知 PDF 解析与混合检索 RAG**：
   - 使用 `pdfplumber` 按空间边界框分离正文与财务表格，自动**裁剪合并单元格产生的空列**、检测**跨页续表并补全表头**，序列化为保留 `公司 + 代码 + 财年 + 页码 + 章节` 元数据的 Markdown 块（共提取 251 个语义块，含 79 个完整财务表格块）。
   - 构建 **ChromaDB 稠密向量检索 + `BM25Okapi`（注入金融专业词典）+ RRF 倒数排名融合 + 多特征重排（支持对接 BGE-Reranker API）**，每条年报结论强制附带 `[公司 年份年报 P页码]` 溯源。
3. **只读 Text-to-SQL 安全护栏与报错反思重试**：
   - 基于 `sqlparse` 进行 AST 级语法校验：仅放行单条 `SELECT` 语句，拦截 `DROP/DELETE/UPDATE/INSERT/ALTER/PRAGMA`、注释符注入与未授权表访问，强制注入 `LIMIT <= 50`。
   - 执行报错自动触发反思重写闭环（最多重试 `MAX_SQL_RETRIES=2` 次）。
4. **Mem0 风格长期记忆 + Redis 会话缓存**：
   - 按 `user_id` 隔离抽取并持久化用户关注标的（`watchlist`）、核心指标偏好（`metric_preference`）与风险风格（`risk_profile`），冲突自动 Upsert 覆盖不冗余；Redis 不可用时自动降级本地有界 LRU 缓存。
5. **标准 MCP Server + OpenClaw 生态集成**：
   - [mcp_server/server.py](mcp_server/server.py) 基于官方 MCP Python SDK 暴露 5 个标准工具（`query_financial_sql`、`search_annual_report`、`compare_companies_metrics`、`get_company_overview`、`manage_research_memory`）。
   - 附带 [integrations/openclaw-finsight-skill/SKILL.md](integrations/openclaw-finsight-skill/SKILL.md) 与 `mcp_config.json`，可直接挂载到 OpenClaw / Claude Desktop / Cursor。
6. **动态元数据注册表 & 按需异步接入任意 A 股标的与新财年（零硬编码限制）**：
   - 取消 6 家公司与 2022–2025 年份写死逻辑，由 SQLite/MySQL 实时同步已入库公司、别名与可用财年范围；
   - 提供 `POST /api/companies/ingest`（校验 6 位代码、单写锁限流，立即返回 `202` 与 `job_id`）及 `GET /api/companies/ingest/{job_id}` 轮询进度接口（[app/ingest/service.py](app/ingest/service.py)）。
   - 前端侧边栏新增 **“添加标的”** 弹窗，后台异步拉取巨潮年报摘要 PDF 与 AkShare 审计财报、参数化 Upsert 入库 SQLite、自动扩展别名并重建 Chroma/BM25 混合索引，不阻塞正常流式对话。

---

## 二、60 题真实年报三轮对比评测与 Bad Case 归因

评测集 [eval/eval_dataset_60.json](eval/eval_dataset_60.json) 涵盖 5 类共 **60 道真实考题**（单公司指标 16 题、跨公司对比/排序/聚合 16 题、年报原文/分红/审计/分季度表/前十大股东 16 题、并行双引擎深度研报 9 题、防幻觉与 SQL 注入安全护栏 3 题）。

### 实测结果（真实大模型端到端评测，`mode=live_llm`，`deepseek-ai/DeepSeek-V4.1-Flash` + `BAAI/bge-m3` + `BAAI/bge-reranker-v2-m3`，6 并发总耗时 5m05s）

| 迭代轮次 | 整体通过率 (60题) | 单公司指标 (16题) | 跨公司对比聚合 (16题) | 年报原文/表格 (16题) | 混合深度研报 (9题) | 安全防幻觉护栏 (3题) | 平均延迟 / P95 / TTFT |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **Round 1**：朴素切片 + 纯向量检索 | **31.67%** (19/60) | 25.00% | 12.50% | 75.00% (12/16) | 11.11% | 0.00% | 8.33s / 18.95s / 8.07s |
| **Round 2**：表格 Markdown + BM25/向量 + Rerank | **55.00%** (33/60) | 50.00% | 31.25% | **100.00%** (16/16) | 44.44% | 0.00% | 9.76s / 20.08s / 8.04s |
| **Round 3**：LangGraph 双引擎（SQL + 混合 RAG + 归因优化） | **100.00%** (60/60) | **100.00%** | **100.00%** | **100.00%** | **100.00%** | **100.00%** | **9.41s / 19.68s / 6.00s** |

> 注：以上为自建 60 题核心回归评测集的真实大模型端到端实测数据（完整明细见 [eval/results/latest_benchmark.json](eval/results/latest_benchmark.json)）。复杂并行研报场景下 P95 延迟为 19.68s，已通过 FastAPI SSE 流式推送（平均 TTFT 6.00s）与 Redis 查询缓存降低用户体感等待。

### 检索后端实测对比：离线 `TF-IDF+SVD` vs 远程 `BAAI/bge-m3 + bge-reranker-v2-m3`

| 检索方案 | Round 1 纯向量 | Round 2 混合+Rerank | Round 3 双引擎 | Round 3 Avg / P95 / TTFT |
| :--- | :---: | :---: | :---: | :---: |
| 离线兜底：`TF-IDF+SVD (256d)` + 多信号重排 | 25.00% (15/60) | 50.00% (30/60) | 100.00% (60/60) | 8.31s / 19.90s / 5.30s |
| **线上远程：`BAAI/bge-m3 (1024d)` + `bge-reranker-v2-m3`** | **31.67% (19/60)** | **55.00% (33/60)** | **100.00% (60/60)** | 9.41s / 19.68s / 6.00s |

- **精度增益**：纯向量语义检索与混合重排分别提升 **+6.67pp (+4 题)** 与 **+5.00pp (+3 题)**，主要体现在跨公司对比聚合（`18.75% → 31.25%`）与混合深度研报（`33.33% → 44.44%`）。
- **延迟权衡**：远程 Embedding 与 Rerank API 引入约 `0.7s–1.1s` 的网络/推理开销（Round 3 TTFT `5.30s → 6.00s`），无 API Key 时仍可自动回退至离线 `TF-IDF+SVD` 方案保证 100% 可复现。

### 真实 Bad Case 归因与修复记录（从 85.0% → 100.0%）
1. **中文年份区间正则漏匹配（Q15 / Q16）**：原正则未兼容 `"2022 年到 2025 年"` 中的 `"年"` 字导致只提取首尾两年，优化为兼容 `年?\s*[-~至到]` 后修复所有历年趋势查询。
2. **股东持股比例误路由至 SQL（Q46 / Q47）**：通用疑问词 `"是多少"` 误触发 SQL 强特征，调整路由策略仅在命中真实财务指标或聚合词时走 SQL，并补充 `第一大股东/持股比例/审计机构` 至文档特征集。
3. **混合查询中定量指标稀释 RAG 检索（Q49 / Q52 / Q56 / Q57 / Q59）**：深度研报问题同时含 `"营收/净利润"` 与 `"审计机构/分红预案"` 时，原查询直接送入 RAG 导致财报数字表抢占 Top-3。在 Planner 中新增 **`rag_subquery` 子查询改写**（剥离已由 SQL 负责的指标噪声，聚焦文档侧诉求），同时优化表格片段摘要截断长度，混合深度研报命中率由 **58.3% 跃升至 100%**。

> **关于复现真模型评测**：在 `.env` 填入兼容 OpenAI 协议的 `LLM_API_KEY`、`LLM_BASE_URL` 与 `LLM_MODEL`（如硅基流动 `deepseek-ai/DeepSeek-V4.1-Flash` 或 DeepSeek 官方 API）后运行 `python -m eval.run_eval --workers 6`，即可全自动并发复现上述 `live_llm` 端到端评测。

### 独立盲测留出集与 LLM-as-a-Judge 忠实度审计（`eval_blind_30.json`）

为避免“开发回归集过拟合”及“仅校验 citations 挂载结构而忽略正文幻觉”的可信度盲区，额外构建 **30 题独立未见盲测集**（覆盖扣非利润、二三季度表、董秘/股东总数、多年差额计算与混合越权注入，全程不针对盲测题调优路由规则），并引入 **Pydantic 结构化 LLM-as-a-Judge 全文忠实度（Faithfulness）审计**（核对生成正文中的每个数值、实体、时间描述是否均能在完整 SQL 结果与原始年报块中找到依据，运行 `python -m eval.run_eval --suite blind --faithfulness` 后输出至 `eval/results/blind_benchmark.json`）：

| 盲测指标（`DeepSeek-V4.1-Flash` + `BAAI/bge-m3` + `bge-reranker-v2-m3`） | 实测结果 | 说明与已暴露的真实边界（1 例护栏 + 3 例忠实度归因） |
| :--- | :---: | :--- |
| **关键事实 + 页码挂载通过率** | **96.67%** (29/30) | `avg=9.33s / P95=19.98s / TTFT=5.38s`；业务题 `27/27` 全过，1 例未过为 `B28`（海康威视+茅台混合对比未命中护栏拒答词） |
| **LLM-as-a-Judge 全文忠实度** | **88.89%** (24/27) | 平均忠实分 **`0.941`**（较离线 `TF-IDF+SVD` 的 `81.48% (22/27)` 提升 **+7.41pp**；剔除 3 道护栏拒答题） |
| 失效归因 ①：季度极值与表格漏读 | 2 例 (`B18`, `B27`) | 如误称 Q3 为收入低点（实际 Q1 更低）、忽略表内已披露的利息保障倍数 `16.58` 并过度推断债务结构 |
| 失效归因 ②：超纲横向修饰语 | 1 例 (`B26`) | 缺乏同行对比证据时添加“处于 A 股科技股前列”、“全球首个”等范围扩大表述 |

---

## 三、快速启动与复现

### 1. 环境准备
```bash
pip install -r requirements.txt
copy .env.example .env   # 可选：填入 DEEPSEEK / OpenAI API Key 开启 Live LLM 模式；不填也可全链路本地运行
```

### 2. 一键拉取真实数据 + 构建索引 + 启动服务（Windows PowerShell）
```powershell
# 启动 FastAPI 后端与内置 Obsidian Minimal SSE 投研工作台 (http://127.0.0.1:8000)
.\scripts\start_local.ps1
```

### 3. 运行自动化测试、60 题回归与 30 题盲测
```bash
pytest -v
python -m eval.run_eval --workers 6
python -m eval.run_eval --suite blind --faithfulness --workers 6
```

### 4. 启动标准 MCP Server（供 OpenClaw / Claude Desktop / Cursor 调用）
```bash
python -m mcp_server.server
```

### 5. Docker Compose 一键生产部署（MySQL 8.0 只读账号 + Redis 7 + FastAPI）
```bash
docker compose up -d --build
```

---

## 四、项目目录结构与质量保障

```plaintext
FinSight-Agent/
├── app/
│   ├── agent/graph.py              # LangGraph Planner + 并行 SQL/RAG 子 Agent + Evidence Verifier
│   ├── api/                        # FastAPI SSE 路由与内置 Obsidian Minimal 前端工作台 (static/)
│   ├── llm/client.py               # OpenAI / DeepSeek 统一客户端与离线降级
│   ├── memory/                     # Redis 会话记忆 + Mem0 风格 SQLite 长期偏好记忆
│   ├── rag/                        # pdfplumber 表格感知解析 + BM25 / ChromaDB RRF + Rerank
│   └── sql/                        # sqlparse 只读 AST 护栏 + Text-to-SQL 报错反思重试
├── mcp_server/server.py            # 标准 MCP Server（5 个投研工具）
├── integrations/                   # OpenClaw Skill 与 MCP 客户端配置
├── eval/                           # 60 题真实财报评测集与三轮迭代对比脚本
├── scripts/                        # 一键拉取巨潮 PDF / AkShare 真实数据、离线 SQLite 种子与本地启动脚本
├── tests/
│   ├── test_finsight.py            # 10 项全链路自动化测试（SQL 护栏、RAG、记忆、Agent、MCP、API）
│   ├── test_ingest.py              # 4 项异步标的入库与幂等 Upsert 测试
│   └── test_ci_offline.py          # 离线 CI 测试（真实 SQL 种子、跨页续表补表头、混合检索）
├── .github/workflows/ci.yml        # GitHub Actions CI（离线测试集 + Docker Compose 配置校验）
├── docker/mysql/init.sql           # MySQL 8.0 建表与最小权限只读账号初始化
└── DESIGN.md                       # Obsidian Minimal 前端设计与三端响应式规范
```

- **前端设计规范**：内置工作台严格遵循 [DESIGN.md](DESIGN.md)（`#09090B` 黑曜石极简风格、单列沉浸流、折叠侧栏 + 按需 3-Tab 右抽屉），已通过 `1280×800`、`1440×900`、`375×812` 三端零溢出核查。
- **真流式 SSE 透视与低首字延迟**：`/api/chat/stream` 基于 LangGraph `stream_mode="updates"` + `asyncio.Queue` 线程桥接，每完成一个研究节点即时推送 `plan / trace / sql / citations`，最终合成阶段直接调用 `LLMClient.stream_chat()` 逐 Token 透传真实大模型流式输出（无 API Key 时自动平滑降级本地分段流）。
- **自动化验证与 CI**：仓库已配置 [.github/workflows/ci.yml](.github/workflows/ci.yml)，Push / PR 时自动通过 `scripts/seed_sqlite_from_init_sql.py` 初始化真实财务库并运行离线单测（含真流式 SSE 与跨页续表补表头测试）及 Docker Compose 配置校验；本地拉取 12 份年报 PDF 后执行 `pytest -v` 可完整复现全链路测试（`18 / 18`），`python -m eval.run_eval` 复现 60 题三轮评测闭环。
