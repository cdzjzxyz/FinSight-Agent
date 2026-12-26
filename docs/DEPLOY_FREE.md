# FinSight-Agent 免费公网 Demo 部署指南（Render / Hugging Face Spaces）

仓库已内置跨平台兼容的 `Dockerfile`（自动监听 `${PORT:-8000}`）、`render.yaml` 与 **`PUBLIC_DEMO_MODE=true`** 公网只读保护开关（禁用无鉴权的 `/api/companies/ingest` 动态拉取与 `/api/settings/llm` 全局 Key 覆盖）。

## 方式 A：Render 免费部署（推荐，GitHub 直连）

1. 打开 [render.com](https://render.com) → 使用 GitHub 账号登录；
2. 点击 **New + → Blueprint**，选择仓库 `cdzjzxyz/FinSight-Agent`；
3. Render 会自动识别根目录 `render.yaml`（已预设 `plan: free`、`PUBLIC_DEMO_MODE=true`、`healthCheckPath: /api/health`）；
4. 如需在线大模型体验，可在环境变量里填入 `LLM_API_KEY`；**不填也可正常运行零成本 `grounded_local` 证据引擎**（含 SQL 查数 + 年报页码溯源 + 轨迹透视）；
5. 等待构建完成即可获得 `https://<service>.onrender.com` 公网链接。

> **提示**：Render 免费实例闲置 15 分钟会休眠，下次打开冷启动约 30–60 秒；投递面试前建议提前访问一次预热。

## 方式 B：Hugging Face Spaces（Docker，2C16G 免费 CPU 额度）

1. 在 [huggingface.co/spaces](https://huggingface.co/spaces) 新建 Space，SDK 选择 **Docker**；
2. 在 **Settings → Variables** 添加：
   - `PORT=7860`
   - `PUBLIC_DEMO_MODE=true`
3. 将本仓库代码推送到 Space Git 仓库即可自动构建上线（`Dockerfile` 已自动兼容 `7860` 端口）。
