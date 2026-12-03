# EduRAG 2C2G 东京 VPS 生产部署与运维手册

本文档面向 **2 核 2 GiB 内存 + 2 GiB Swap 的东京 VPS**，使用预构建镜像 + 托管向量库（Qdrant Cloud 首尔 `ap-northeast-2`）实现低内存、公网可展示、可防刷的生产部署。

---

## 1. 架构与内存预算

`docker-compose.prod.yml` 默认仅编排 4 个核心容器，合计内存硬上限约 **1.54 GiB**（为 Linux 内核与系统守护进程预留 ~460 MiB 空间）：

| 服务 | `mem_limit` | 端口暴露 | 职责说明 |
| --- | --- | --- | --- |
| `caddy` | `128m` | `80`, `443` | 自动签发 Let's Encrypt HTTPS、托管 Vite 静态构建产物、关闭缓冲（`flush_interval -1`）反代 SSE 并覆写传递真实客户端 IP |
| `postgres` | `450m` | 不暴露宿主机 | `shared_buffers=192MB`、`max_connections=40`、`work_mem=4MB`、`effective_cache_size=384MB` |
| `api` | `450m` | 不暴露宿主机 | FastAPI 异步连接池、BM25 课程域 LRU、Cloud Rerank、Query Cache、IP 限流与预算熔断 |
| `worker` | `512m` | 不暴露宿主机 | 独立单并发后台解析进程（`SKIP LOCKED` 消费 `ingest_jobs`，响应 `SIGTERM` 优雅退出） |

> 如需临时压测或应急切换本地 Qdrant，可通过 `--profile local-qdrant` 启动内部 `qdrant` 容器（`mem_limit: 384m`）。

---

## 2. 宿主机初始化（一次性）

> **严禁在 2C2G VPS 宿主机执行 `docker build` 或 `npm run build`**（Node/Rust/依赖编译极易触发 OOM）。所有镜像必须在本地开发机或 GitHub Actions 构建完成后推送/传输到 VPS。

1. **确认至少 2 GiB Swap**：
   ```bash
   free -h
   # 若 Swap 为 0，按需创建 2G swapfile：
   sudo fallocate -l 2G /swapfile && sudo chmod 600 /swapfile
   sudo mkswap /swapfile && sudo swapon /swapfile
   echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
   ```
2. **防火墙仅放行必要端口**：`22/tcp`（SSH）、`80/tcp`、`443/tcp`、`443/udp`（HTTP/3 可选）。`5432` 与 `8000` 由 Docker 内网隔离，禁止对公网开放。
3. **DNS 解析**：将你的域名（例如 `demo.example.com`）的 A 记录指向东京 VPS 公网 IP，等待生效后再启动 Caddy 申请证书。

---

## 3. 准备云端依赖与生产配置

1. **Qdrant Cloud（首尔 `ap-northeast-2`）**：
   - 创建 Free Tier 集群（东京 VPS 到首尔区域延迟低且稳定），获取集群 Endpoint 与 API Key。
   - 若本地已有验证好的数据（例如 `744` 个 chunks），参考 [docs/ed-04-evaluation.md](ed-04-evaluation.md) 在本机完成一次性向量导入或迁移后再上线。
2. **对象存储二选一**：
   - **默认共享卷（零额外配置）**：`EDURAGE_STORAGE_BACKEND=local`，`api` 与 `worker` 共同挂载同一个持久化卷 `edurage_storage:/data/storage`。
   - **阿里云 OSS 东京区（`oss-ap-northeast-1`）**：将 `EDURAGE_STORAGE_BACKEND=oss`，填写 `EDURAGE_OSS_ENDPOINT=oss-ap-northeast-1.aliyuncs.com`、`EDURAGE_OSS_BUCKET` 与 RAM 子账号密钥，保持 `EDURAGE_OSS_VIRTUAL_HOST=true`。
3. **生成 `.env.prod`**：
   ```bash
   cp .env.prod.example .env.prod
   ```
   至少修改以下必改项（`EDURAGE_AUTH_REQUIRED=true` 下若 `EDURAGE_JWT_SECRET` 仍为占位符或长度 < 16，API 会直接 Fail-Closed 拒绝启动）：
   - `EDURAGE_SITE_DOMAIN` 与 `EDURAGE_CORS_ORIGINS`
   - `POSTGRES_PASSWORD` 与 `EDURAGE_POSTGRES_DSN` 中的密码
   - `EDURAGE_QDRANT_URL`（`*.ap-northeast-2-0.aws.cloud.qdrant.io`）与 `EDURAGE_QDRANT_API_KEY`
   - `EDURAGE_LLM_API_KEY`（DeepSeek）、`EDURAGE_EMBEDDING_API_KEY` / `EDURAGE_RERANK_API_KEY`（DashScope）
   - `EDURAGE_JWT_SECRET`（建议 `python3 -c "import secrets; print(secrets.token_urlsafe(48))"`）
   - `EDURAGE_ADMIN_PASSWORD`

---

## 4. 本地 / CI 预构建镜像与 VPS 上线

### 方式 A：本地开发机构建并导出传输（适合无镜像仓库）
```bash
# 在本地开发机（Linux amd64 或使用 buildx --platform linux/amd64）：
docker build -f docker/Dockerfile -t edurage-api:prod .
docker build -f docker/Dockerfile.web -t edurage-web:prod .
docker save edurage-api:prod edurage-web:prod | gzip > edurage-images.tar.gz

# 上传到东京 VPS 后导入并启动：
scp edurage-images.tar.gz .env.prod docker-compose.prod.yml user@vps:~/edurage/
ssh user@vps "cd ~/edurage && docker load < edurage-images.tar.gz && docker compose --env-file .env.prod -f docker-compose.prod.yml up -d --no-build"
```

### 方式 B：通过镜像仓库拉取（推荐配合 CI）
在 `.env.prod` 或环境变量中指定 `EDURAGE_API_IMAGE` 与 `EDURAGE_WEB_IMAGE`，在 VPS 直接拉取启动：
```bash
docker compose --env-file .env.prod -f docker-compose.prod.yml pull
docker compose --env-file .env.prod -f docker-compose.prod.yml up -d --no-build
```

---

## 5. 上线后初始化（管理员、公开课程与示例提问）

1. **验证健康状态与 Fail-Closed 鉴权**：
   ```bash
   curl -fsS https://your-domain.example.com/api/v1/health
   curl -fsS https://your-domain.example.com/api/v1/auth/me
   ```
   - API 启动时会自动同步 `EDURAGE_ADMIN_USERNAME` / `EDURAGE_ADMIN_PASSWORD` 管理员账号并执行数据库增量迁移。
2. **登录管理员并上传 / 预置公开演示课程**：
   - 打开首页右上角点击 **「管理员登录」**，使用管理员账号登录后，公开课程与课件管理界面即可直接上传 PDF/PPTX/DOCX 课件；所有入库课件默认 `visibility='public'`，访客无需登录即可浏览、提问并查看基于本机 `X-Session-ID` 隔离的历史问答。
3. **定制 3 秒体验示例卡片**：
   - 修改 `.env.prod` 中的 `EDURAGE_SHOWCASE_PROMPTS_JSON`（支持全局数组或按课程代码映射），然后重启 `api` 容器即可生效：
     ```bash
     docker compose --env-file .env.prod -f docker-compose.prod.yml restart api
     ```

---

## 6. Qdrant Cloud 免费集群每日保活（Cron）

Qdrant Cloud 免费实例长期无流量可能进入休眠。建议在东京 VPS 宿主机配置每日定时探活（复用已运行容器环境，无需在宿主机安装额外 Python 依赖）：

```bash
crontab -e
```

添加每日 UTC 03:00 探活任务（对应东京时间 12:00）：
```cron
0 3 * * * cd /home/ubuntu/edurage && docker compose --env-file .env.prod -f docker-compose.prod.yml exec -T api python /app/scripts/keepalive_qdrant.py >> /var/log/edurage-keepalive.log 2>&1
```

也可直接在具备 Python + `httpx` 的环境中运行（需把 `scripts/` 挂载或安装到运行目录）：
```bash
python -m scripts.keepalive_qdrant --env-file .env.prod
```

---

## 7. GitHub Actions 自动部署配置（`.github/workflows/deploy.yml`）

仓库已内置面向 2C2G 东京 VPS 的自动化构建与零停机上线流水线（[.github/workflows/deploy.yml](../.github/workflows/deploy.yml)），推代码到 `main` 或手动触发 `workflow_dispatch` 时会自动按改动范围执行前端（`/app/edurag/` 子路径打包并原子替换 `/var/www/edurag`）与后端（云端构建 `linux/amd64` 镜像推至 GHCR 并在 `/opt/apps/edurag` 滚动更新 `api`、`worker`）部署。

### 所需 GitHub Secrets 清单

在 GitHub 仓库 `Settings -> Secrets and variables -> Actions` 中配置：

| Secret 名称 | 必填 | 说明 |
| --- | --- | --- |
| `VPS_HOST` | 是 | 东京 VPS 公网 IP 或解析域名 |
| `VPS_USER` | 是 | 具备 `/var/www/edurag` 写权限与 Docker 权限的 SSH 用户名 |
| `VPS_SSH_KEY` | 是 | 对应的 OpenSSH 私钥全文 |
| `VPS_PORT` | 否 | SSH 端口，未设置时默认 `22` |

> 流水线推送/拉取 GHCR 镜像使用工作流内置的 `GITHUB_TOKEN`（`packages: write`），并在部署结束后自动在 VPS 执行 `docker logout ghcr.io`，无需额外配置个人 PAT。

### 按 `:sha-<hash>` 标签回滚后端版本

每次构建后端镜像都会同时打上 `:prod` 与 `:sha-<7位短hash>` 两个标签。如需快速回滚到历史稳定版本：

```bash
ssh <VPS_USER>@<VPS_HOST>
cd /opt/apps/edurag

# 1. 拉取指定历史 SHA 标签并覆盖本地 :prod 引用（或临时在 docker-compose.vps.yml / .env.prod 中指定该 tag）
docker pull ghcr.io/<小写owner>/edurag-api:sha-<7位hash>
docker tag ghcr.io/<小写owner>/edurag-api:sha-<7位hash> ghcr.io/<小写owner>/edurag-api:prod

# 2. 仅重建 api 与 worker，不重启 postgres
docker compose --env-file .env.prod -f docker-compose.vps.yml up -d --no-build api worker

# 3. 确认健康检查通过
curl -fsS http://127.0.0.1:8002/api/v1/health
```
