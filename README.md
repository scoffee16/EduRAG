<h1 align="center">EduRAG</h1>

<p align="center">
  <strong>面向高校实验课的课程级 RAG 教学助手</strong><br/>
  上传课件 → 混合检索 → 流式、带页码引用的 Markdown / LaTeX 回答
</p>

<p align="center">
  <a href="https://github.com/scoffee16/EduRAG/actions/workflows/ci.yml"><img src="https://github.com/scoffee16/EduRAG/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-green.svg" alt="License: MIT"></a>
  <img src="https://img.shields.io/badge/python-3.11%2B-blue.svg" alt="Python 3.11+">
  <img src="https://img.shields.io/badge/node-20%2B-339933.svg" alt="Node 20+">
</p>

## 简介

EduRAG 是一个**可自托管的课程级 RAG 问答系统**：把 PDF / PPTX / DOCX 课件导入某一门课程后，学生可以用自然语言提问；系统先在该课程资料中做**向量 + 关键词混合检索**，再生成带**页码 / 幻灯片 / 章节**引用的 Markdown / LaTeX 回答。

回答优先来自课程资料；当课程资料检索不到相关片段时，按「Bing 网页搜索 → 模型通用知识」降级，并显式标注来源。适合课程组资料助手、实验课答疑与私有课件检索。

## 特性

- **课程域隔离与访客会话隔离**：资料按课程归属与可见性（`public` / `private`）隔离；公网访客通过 `X-Session-ID` 隔离各自历史记录，写操作受管理员 JWT（Fail-Closed）保护。
- **混合检索 + 云端精排**：Qdrant 稠密召回（Top 20）与课程域 LRU 缓存的 `bm25s + jieba` 稀疏召回（Top 10）做去重并集后交由 DashScope `qwen3-rerank` 精排；精排关闭、超时或异常时优雅降级为纯向量排序。
- **可核验引用**：按「文档 + 页码 / 幻灯片 / 章节」去重，附原文片段、模态、OCR 与图注来源信息。
- **结构感知解析**：PDF / PPTX / DOCX 按页、幻灯片、标题层级解析；扫描版 PDF 可选择开启 Tesseract OCR（受 `EDURAGE_OCR_MAX_PAGES` 上限保护）。
- **上传即图结构识别**：图片占比高、文本少的 PDF 页面（流程图 / 思维导图 / 图表 / 表格截图）在上传解析时交给多模态模型，生成结构化描述并作为独立 `figure` 块参与检索与引用；由 `EDURAGE_VLM_ENABLED` 控制（课件场景建议开启，`.env.example` 默认关闭以免新环境产生付费调用）。
- **流式回答 + 分段耗时 + 断连取消**：SSE 逐 token 返回，前端边收边渲染；客户端断开连接时主动关闭上游 LLM 流；`timings` 返回检索 / 首字 / 生成各阶段耗时。
- **查询缓存与追问改写**：基于 PostgreSQL `query_cache` 按 `(course_id, course_version, normalized_query)` 缓存干净命中回答，文档变更自动递增版本失效；支持基于 `recent_turns` 的轻量追问改写。
- **证据上下文预算**：注入 Prompt 的片段按相关性前缀受字符预算约束，超出预算的命中记入 `dropped_hits`。
- **异步持久化队列与存储解耦**：支持进程内 `BackgroundTasks`（本地开发）与 PostgreSQL `ingest_jobs`（`SKIP LOCKED` + 独立优雅停机 `worker`）切换；对象存储抽象支持 `local` 共享卷、阿里云 OSS 东京区（`oss-ap-northeast-1`）与 `minio`。
- **防刷与预算熔断**：内置有限内存按 IP 滑动窗口限流（10k IP LRU）、登录接口独立防爆破限流与 PostgreSQL `daily_usage` 每日请求/Token 预算熔断（缓存命中免扣 Token）。
- **生产级 2C2G 部署编排**：提供 `docker-compose.prod.yml`（Caddy 自动 HTTPS + 无缓冲 SSE 反代 + 450MB 调优 Postgres + API + Worker）与“3 秒体验”一键示例问题卡片。

## 架构

![EduRAG 系统架构](docs/assets/edurage-architecture.png)

React 18 + Vite 前端 → FastAPI `/api/v1` → 导入管线 / 混合检索 / 引用生成；数据落在 Qdrant（向量）、PostgreSQL（元数据与历史）、MinIO（原始文件），模型调用 DeepSeek Chat 与 DashScope `text-embedding-v3`，图表理解可选接入 OpenAI-compatible 视觉模型（如 Qwen-VL）。

> 可交互版本（缩放 / 深浅色）：[architecture.html](docs/assets/edurage-architecture.html) · 问答链路图：[rag-flow.png](docs/assets/edurage-rag-flow.png)

## 快速开始

**前置条件**：Docker + Docker Compose v2、Node.js 20+、DeepSeek 与 DashScope API Key。

```powershell
git clone https://github.com/scoffee16/EduRAG.git
cd EduRAG
Copy-Item .env.example .env    # 填入两个 API Key，并设置 EDURAGE_ALLOW_CLOUD_UPLOAD=true
docker compose up -d --build   # API :8000 + PostgreSQL + Qdrant + MinIO
```

```powershell
cd frontend
npm install
npm run dev                    # 源码见 https://github.com/scoffee16/EduRAG/tree/main/frontend
```

- 项目源码仓库：<https://github.com/scoffee16/EduRAG>
- API 契约与文档：[docs/ed-04-api.md](https://github.com/scoffee16/EduRAG/blob/main/docs/ed-04-api.md) · 健康检查接口源码：[health.py](https://github.com/scoffee16/EduRAG/blob/main/src/edurage/api/v1/endpoints/health.py)
- Windows 也可双击 [start_edurage.bat](https://github.com/scoffee16/EduRAG/blob/main/start_edurage.bat) 一键启动（首次使用前同样需要配置 `.env`）
- 本地开发 / IDE（`.venv` 解释器、依赖安装与启动脚本）：见 [docs/development.md](https://github.com/scoffee16/EduRAG/blob/main/docs/development.md)

## 配置

运行时配置全部通过 `EDURAGE_*` 环境变量提供，共 90 项，完整清单见 [.env.example](.env.example)；面向 2C2G 东京 VPS 生产的环境变量模板见 [.env.prod.example](.env.prod.example) 与 [docs/deployment-prod.md](docs/deployment-prod.md)。最常改的几项：

| 变量 | 说明 |
| --- | --- |
| `EDURAGE_LLM_API_KEY` / `EDURAGE_EMBEDDING_API_KEY` | 必填：DeepSeek 对话 + DashScope 向量 |
| `EDURAGE_ALLOW_CLOUD_UPLOAD` | 上传开关，默认 `false`；改为 `true` 表示允许课件发往云 API |
| `EDURAGE_LLM_MODEL` / `EDURAGE_EMBEDDING_MODEL` | 模型名，默认 `deepseek-chat` / `text-embedding-v3` |
| `EDURAGE_OCR_ENABLED` | 扫描版 PDF OCR，默认关闭（需本机 Tesseract） |
| `EDURAGE_CONTEXT_MAX_CHARS` | 注入 Prompt 的证据字符预算，默认 `4000` |
| `EDURAGE_VLM_ENABLED` / `EDURAGE_VLM_MODEL` | 上传时图结构识别开关与视觉模型名；课件场景建议开启 |
| `EDURAGE_API_RATE_LIMIT_PER_MINUTE` / `EDURAGE_API_MAX_CONCURRENCY` | 单进程限流与并发（默认 60/min、2） |

> `.env` 已被 `.gitignore` 忽略，不会提交。Compose 会为 API 注入容器内部服务地址；`.env.example` 中的存储地址面向宿主机本地开发。

## API

接口统一以 `/api/v1` 为前缀，错误响应为 `{"error":{"code","message"},"request_id"}`：

- `POST /auth/login` / `GET /auth/me` 管理员 JWT 登录与鉴权状态检查；`GET /showcase` 获取“3 秒体验”一键示例提问卡片
- `POST /upload` 上传课件（异步，支持入队 `ingest_jobs`）、`GET /documents` / `GET /documents/{id}` / `DELETE /documents/{id}` 文档管理与解析进度
- `POST /query` 课程范围内问答（JSON，返回分段 `timings`）
- `POST /query/stream` 同一请求体的 SSE 流式问答（`meta` / `token` / `done` / `error` 事件）
- `GET /history` 查询历史（含每条记录的 `timings` 快照）
- `GET /courses` / `POST /courses` / `DELETE /courses/{code}` 课程管理
- `GET /health` / `GET /health/ocr` 健康检查

完整字段、错误码与限制见 [docs/ed-04-api.md](docs/ed-04-api.md)。

## 测试与评估

```powershell
python -m pip install -e ".[dev]"
python -m pytest -q                  # 后端离线测试套件（无网络）
python -m ruff check .
cd frontend; npm install; npm test   # 前端单元测试
```

检索评估有两层：**离线融合回归**（8 题 golden set，确定性、不调外部 API）与**真实课件评测**（40 题、标注 gold page，调用真实 embedding/rerank/LLM）：

```powershell
python -m scripts.evaluate_retrieval --mode both      # 离线：Recall@5 0.625 → 1.000，MRR 0.531 → 0.906
python -m scripts.evaluate_courseware --mode all      # 真实语料：纯向量 vs BM25 + qwen3-rerank 对照
python -m scripts.evaluate_answers --limit 20         # 生成层：faithfulness / 引用覆盖率（LLM judge）
python -m scripts.evaluate_figures --mode both        # VLM 图表：figure_recall@5 / figure 页准确率
```

真实课件评测结果（40 题，page-level gold，Qdrant Cloud 首尔 `ap-northeast-2` + DashScope `qwen3-rerank`）：**纯向量 Recall@5 `0.9750`、MRR `0.7238`；启用 `bm25s + jieba` 与 `qwen3-rerank` 后 Recall@5 保持 `0.9750`，MRR 显著提升至 `0.9437`**（消除了早期简单 n-gram + RRF 带来的检索回退，详细演化见 [docs/ed-04-evaluation.md](docs/ed-04-evaluation.md)）。生成层（20 题、189 条论断）：faithfulness `0.853`、引用覆盖率 `0.720`。VLM 图表离线 fixture（10 页）：`figure_recall@5` 0 → 1.0，图表页准确率 0 → 1.0；另用 `qwen3-vl-plus` 在 75 页真实课件上验证：75 页 → 91 个 chunk，其中 5 个 figure 块，第 7 页流程图问题 top-1 命中并引用 page 7（见 [docs/ed-04-ingest.md](docs/ed-04-ingest.md)）。

性能方面，真实问答链路的检索 P50 约 179 ms / P95 约 230 ms，首字约 1.0 s、端到端约 1.9 s，其中 LLM 生成占约 85%——详见 [docs/ed-05-performance.md](docs/ed-05-performance.md)，可用 `python -m scripts.benchmark_retrieval` 复现。

CI 包含 Python 3.11 / 3.12 / 3.13 后端测试、前端构建与测试、`docker compose config` 与 `docker compose -f docker-compose.prod.yml config` 静态校验。

## 已知限制

- **本地 Compose 默认配置仅用于开发**：生产部署请使用 [docker-compose.prod.yml](docker-compose.prod.yml) 与 [.env.prod.example](.env.prod.example)，开启 `EDURAGE_AUTH_REQUIRED=true`、非占位 JWT 密钥与域名 HTTPS（详见 [docs/deployment-prod.md](docs/deployment-prod.md)）。
- **依赖第三方云 API**：默认使用 DeepSeek + DashScope，课件片段与问题会发送到对应服务，不支持离线推理；VLM 图表理解还需要额外的视觉模型 Key。
- **单机轻量扩展边界**：限流器、并发槽位与课程域 BM25 LRU 为单进程内存实现，适合 2C2G 单节点生产；若需多副本横向扩展，需将限流与稀疏索引外置。
- **引用粒度有限**：到页 / 幻灯片 / 章节；OCR 仅处理扫描版 PDF 页面（单文档上限 `EDURAGE_OCR_MAX_PAGES` 页）。
- **VLM 图表理解有限**：仅对图片占比高、文本少的 PDF 页面触发，且只覆盖位图图片区域；用矢量路径绘制的流程图/树/坐标图（真实中文课件里很常见）目前不会被发现，计划见 [docs/ed-04-ingest.md](docs/ed-04-ingest.md) 的矢量图章节；每页重复的模板小图/装饰条会在渲染前被过滤；描述受模型 400 token 输出上限约束（密集图可能被截断）；PPTX/DOCX 图表尚未支持；figure 块作为原子描述可超过 `chunk_size`。
- **追问能力为轻量最近 2 轮改写**：`recent_turns` 仅用于检索前的独立问题改写，不包含跨会话长期记忆系统。
- **规划项未实现**：矢量图形与布局模型识图、知识图谱、Agent 工具链等。

## 文档

- [docs/deployment-prod.md](docs/deployment-prod.md) — 2C2G 东京 VPS 生产部署、预构建镜像发布与每日 Qdrant 保活指南
- [docs/development.md](docs/development.md) — 本地开发、Docker 流程、流式/基准/评测命令、常见问题
- [docs/ed-04-api.md](docs/ed-04-api.md) — API 契约、SSE 流式协议与限制
- [docs/ed-04-ingest.md](docs/ed-04-ingest.md) — 解析、分块、OCR、VLM 图表与元数据
- [docs/ed-04-evaluation.md](docs/ed-04-evaluation.md) — 离线回归、真实语料检索与生成层评测
- [docs/ed-05-performance.md](docs/ed-05-performance.md) — 分段耗时埋点、P50/P95 实测与复现
- [docs/db-fields.md](docs/db-fields.md) — 数据库关键字段与引用/状态机字段说明
- [docs/context-management.md](docs/context-management.md) — 证据预算与上下文管理边界

## 贡献

欢迎通过 Issue 反馈问题、通过 PR 提交改进。提交前请运行 `python -m ruff check .` 与 `python -m pytest -q`，涉及前端时再运行 `npm run build` 与 `npm test`；CI 会在 Python 3.11 / 3.12 / 3.13 与 Node 上验证。

## 许可证

本项目以 [MIT License](LICENSE) 开源。

Copyright (c) 2026 EduRAG contributors
