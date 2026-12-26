# DESIGN.md — FinSight-Agent 前端设计与布局规范（Obsidian Minimal Edition）

> **设计声明**：本规范定义 `FinSight-Agent` 的唯一视觉与布局契约，严格面向 [app/api/static/](file:///C:/Users/10971/.gemini/antigravity/scratch/FinSight-Agent/app/api/static/) 执行。任何前端改动必须先对照本规范与负面清单，并在浏览器实机截图核验。

---

## 1. 产品定位与视觉气质（Aesthetic Direction）

- **产品类型**：机构级 A 股财报深度解析与多 Agent 智能投研工作台
- **视觉关键词**：**极简暗黑** · **精密克制** · **沉浸阅读**
- **参考标杆**：
  - **Linear / Vercel / Raycast**：纯正中性炭黑底色（Obsidian Zinc，绝非廉价深蓝）、`1px` 极细半透明微光边、纯白主 CTA、零多余装饰
  - **Perplexity Finance / Claude**：居中沉浸式单栏研报阅读流、无卡片嵌套的编辑级排版、回答顶部单行可折叠「思考与执行轨迹」胶囊 + 横向可点击原文信源条
- **主题模式**：**Obsidian Dark（极简高级暗黑终端）为默认主主题**；全站统一冷静中性灰黑层级，严禁高饱和彩虹色块喧宾夺主。

---

## 2. 色彩系统（60-30-10 中性炭黑纪律）

> 禁止使用廉价深蓝暗黑（`#0b1120` / `#1e293b`）、霓虹紫蓝渐变与刺眼亮蓝气泡；所有组件必须引用语义变量。

```css
:root {
  /* 60% 主画布（纯正中性炭黑，零蓝偏） */
  --bg-canvas: #09090b;

  /* 30% 表面层级（侧栏、输入框、卡片、悬停态） */
  --bg-sidebar: #0c0c0e;
  --bg-surface: #111114;
  --bg-elevated: #18181b;
  --bg-hover: #1f1f24;

  /* 极细 1px 微光边框（Linear / Raycast 质感核心） */
  --border-subtle: rgba(255, 255, 255, 0.07);
  --border-default: rgba(255, 255, 255, 0.11);
  --border-strong: rgba(255, 255, 255, 0.2);
  --inner-sheen: inset 0 1px 0 rgba(255, 255, 255, 0.045);

  /* 文字层级（严格满足 WCAG AA 对比度） */
  --text-primary: #fafafa;
  --text-secondary: #a1a1aa;
  --text-muted: #71717a;

  /* 10% 唯一高光强调色（Vercel/Linear 风格高对比纯白主按钮） */
  --accent-solid: #fafafa;
  --accent-solid-text: #09090b;
  --accent-ring: rgba(255, 255, 255, 0.24);

  /* 低饱和语义色（仅用于涨跌数据、护栏状态与微小指示点，严禁大面积铺底） */
  --semantic-up: #34d399;
  --semantic-up-soft: rgba(52, 211, 153, 0.1);
  --semantic-down: #f87171;
  --semantic-down-soft: rgba(248, 113, 113, 0.1);
  --semantic-cite: #f59e0b;
  --semantic-cite-soft: rgba(245, 158, 11, 0.1);
}
```

### 六家覆盖标的固定图表色板（低眩光暗底优化）

| 公司 | 代码 | 图表色 |
| :--- | :---: | :---: |
| 贵州茅台 | `600519` | `#f87171` |
| 宁德时代 | `300750` | `#34d399` |
| 比亚迪 | `002594` | `#60a5fa` |
| 美的集团 | `000333` | `#c084fc` |
| 科大讯飞 | `002230` | `#fbbf24` |
| 恒瑞医药 | `600276` | `#22d3ee` |

---

## 3. 字体与排版层级（Typography）

- **UI 无衬线字体**：`"Inter", -apple-system, BlinkMacSystemFont, "PingFang SC", "Microsoft YaHei", sans-serif`
- **等宽数据/代码字体**：`"JetBrains Mono", "Cascadia Code", Consolas, ui-monospace, monospace`

| 层级 | 字号 / 行高 | 字重 | 规则 |
| :--- | :--- | :---: | :--- |
| Hero 居中主标 | `30px` / `1.22` | `600` | `letter-spacing: -0.03em; text-wrap: balance` |
| 对话问题标题 | `19px` / `1.35` | `600` | Perplexity 风格全宽居中问题主标，彻底抛弃蓝底气泡 |
| 看板大 KPI | `24px` / `1.15` | `600` | 强制 `font-variant-numeric: tabular-nums` |
| 研报小节标题 (`H3`) | `14.5px` / `1.4` | `600` | 与正文直接排布在主画布，不套外层白框/灰框 |
| 正文阅读流 | `14.5px` / `1.75` | `400` | 阅读宽度严格限制 `max-width: 780px` |
| 极简无竖线数据表 | `12.5px` / `1.55` | `400 / 500` | 仅保留极细水平底边线，`tabular-nums`，数值右对齐，公司名禁止折行 |
| 折叠胶囊 / 元数据 | `12px` / `1.4` | `500` | 耗时与 SQL 片段使用等宽字体 |

---

## 4. 布局骨架与空间纪律（Layout Architecture）

### 4.1 全局应用壳层

```text
+------------------+--------------------------------------------------------+
| Quiet Rail 212px | Minimal Topbar 48px (Breadcrumb | Mode | Mem | Clear)  |
|                  +--------------------------------------------------------+
| FinSight         |                                                        |
|                  |      [Centered Editorial Stream  max-width: 780px]     |
| • 智能投研        |        Question Title (19px)                           |
| • 数据看板        |        [✓ 双引擎完成 · 35ms · 展开轨迹与 SQL ▾]         |
| • 年报与 SQL      |        [信源 1] [信源 2 · P2] [信源 3 · P4]              |
| • 评测实验室      |        Clean Prose + Borderless Financial Table        |
|                  |                                                        |
| [Spacer]         |      [Floating Obsidian Omnibox Composer]              |
| 偏好记忆 / API   |                                                        |
+------------------+--------------------------------------------------------+
```

- **单层滚动与主题融合滚动条**：
  - 锁定 `html, body { height: 100%; overflow: hidden; }` 与壳层 `height: 100dvh`，仅允许明确划定的内部面板垂直滚动，严禁双层嵌套滚动条与整页横向滚动条；
  - 全局配置 `scrollbar-width: thin` 与半透明极细圆角滑块，杜绝暗黑界面出现系统默认白色粗滚动条。
- **彻底移除右侧常驻调试栏（最多 2 个常驻栏）**：
  - 主投研台为 **可折叠左侧栏（`212px`）+ 沉浸居中主画布（`minmax(0, 1fr)`）**；
  - LangGraph 轨迹、原文溯源与只读 SQL 审计默认收纳为回答顶部单行可展开胶囊，同时支持点击打开按需 **右侧 Tab 透视抽屉（轨迹 / 溯源 / SQL）**，且所有节点详情必须格式化为人类可读中文摘要，严禁暴露 `key=value` 原始后端日志；
  - 后端遥测（库表记录数、年报切片数、缓存策略、模型模式、MCP 工具数）收纳进左下角 **状态绿点 Popover**，保持侧栏与顶栏零技术噪音。
- **去除所有视觉噪点**：
  - 侧边栏导航项**严禁挂数字/英文小胶囊**（去除 `SSE`、`6家`、`12 PDF`、`60题`）；
  - 顶栏仅保留极简面包屑 + 模式切换 + 记忆抽屉入口 + 清空按钮，严禁堆放彩色横幅与散落输入框；
  - 回答直接排版在主画布上，彻底取消“套壳大卡片”。
- **全局滑出抽屉**：
  - **官方 PDF 原页核验抽屉**（`min(760px, 92vw)`）：点击任意年报信源芯片滑出，上方完整展示巨潮原版 PDF 高清图（`flex-shrink: 0; min-height: 460px`），下方展示 `pdfplumber` 解析出的结构化 Markdown。
  - **长期记忆抽屉（Mem0）**（`min(400px, 90vw)`）：按需呼出管理用户关注标的、指标与风险偏好。
- **响应式断点**：
  - `>= 1024px`：左轨 `212px` + 主画布 `minmax(0, 1fr)`；
  - `< 768px`：单列 `height: 100dvh`，侧栏自动转为底部 `58px` 极简 4 标签栏，零页面级横向溢出，主按钮高度 `>= 40px`。

---

## 5. 负面清单（Strict Anti-Patterns）

- ❌ **严禁右侧常驻 8 个花花绿绿的调试卡片框**。
- ❌ **严禁高饱和亮蓝用户气泡、大面积亮绿/亮黄横幅与彩虹徽章堆砌**。
- ❌ **严禁廉价深蓝底色（`#0b1120`）与霓虹发光渐变边框**。
- ❌ **严禁使用 Emoji 替代线性 SVG 图标**。
- ❌ **严禁在对话正文直接吐出未清洗的 PDF 页眉与半截残字（如 `界”。`）**。
- ❌ **严禁表格带厚重四周边框与竖线网格**（只用极细水平分隔线）。
- ❌ **严禁暴露原始 `key=value` 后端日志、未解析 Markdown 管道符（`|| ... ||`）或系统默认白色粗滚动条**。
- ❌ **严禁跳过笔记本 `1280×800`、桌面 `1440×900` 与移动端 `375×812` 三视口实机视觉核验**。
