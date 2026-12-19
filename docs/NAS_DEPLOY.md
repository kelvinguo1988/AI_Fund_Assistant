# NAS 部署实况（QNAP Container Station）

> 记录 2026-12-19 实际执行过的部署流程。README 的「NAS 本地构建」段描述的是
> `docker compose build` 路径，与线上实际运行的容器命名/端口不一致 —— 线上是
> **按 commit 短哈希打 tag 的镜像 + 一份不进 git 的 run compose**。本文以线上实况为准。

## 线上现状

| 项 | 值 |
| --- | --- |
| 主机 | `admin@192.168.1.174`（`NAS-NSK`，QNAP，x86_64，Docker 走 Container Station） |
| 源码目录 | `/share/CACHEDEV1_DATA/Container/AI_Fund_Assistant`（`/share/Container` 是它的软链） |
| docker 命令 | `/share/CACHEDEV1_DATA/.qpkg/container-station/bin/docker`（不在默认 PATH 里） |
| compose project | `ai_fund_assistant` |
| 容器名 | `ai_fund_assistant-backend` / `ai_fund_assistant-frontend` |
| 镜像 tag | `ai_fund_assistant-{backend,frontend}:<commit 短哈希>` |
| 端口 | 后端 `32803:8000`、前端 `32804:80`（宿主 8000 被 live-recorder 占用，80 不发布） |
| 网络 | `ai_fund_assistant_fund-quant-network`（已存在，compose 里声明为 external） |
| 数据 | `./data`（SQLite）、`fund_name_cache.json` 两个 bind mount |
| 访问 | http://192.168.1.174:32804 |

**NAS 上没有 git**，源码靠开发机 `git archive` 推过去。NAS 的 `.git` 目录是旧的，
不要用它判断线上代码版本 —— 版本看顶栏徽标或 `GET /api/system` 的 `build_sha`。

## 部署步骤

在开发机执行（`$SHA` 为要上线的 commit）：

```bash
SHA=$(git rev-parse --short HEAD)

# 1. 只推 git 跟踪的文件；.env / data / docker-compose.nas*.yml 不会被覆盖
git archive --format=tar $SHA | gzip -6 \
  | ssh admin@192.168.1.174 "gunzip -c | tar -xf - -C /share/Container/AI_Fund_Assistant"

# 2. 在 NAS 上构建两个镜像（基础镜像与镜像源 NAS 上已有，约 3~6 分钟）
ssh admin@192.168.1.174 "
  cd /share/Container/AI_Fund_Assistant
  D=/share/CACHEDEV1_DATA/.qpkg/container-station/bin/docker
  \$D build --build-arg APP_BUILD_SHA=$SHA \
      --build-arg APT_MIRROR_HOST=mirrors.tuna.tsinghua.edu.cn \
      --build-arg PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple \
      -t ai_fund_assistant-backend:$SHA ./backend
  \$D build --build-arg NPM_REGISTRY=https://registry.npmmirror.com \
      -t ai_fund_assistant-frontend:$SHA ./frontend"

# 3. 用 run compose 接管容器（端口/挂载/网络与线上一致）
ssh admin@192.168.1.174 "
  cd /share/Container/AI_Fund_Assistant
  TAG=$SHA /share/CACHEDEV1_DATA/.qpkg/container-station/bin/docker \
    compose -p ai_fund_assistant -f docker-compose.nas-run.yml up -d"

# 4. 验证
curl -s http://192.168.1.174:32803/api/system | grep -o '"build_sha":"[^"]*"'
curl -s -o /dev/null -w '%{http_code}\n' http://192.168.1.174:32804/
```

`docker-compose.nas-run.yml` 不进 git（和 `docker-compose.nas.yml` 一样是机器本地文件），
内容见文末附录。第一次接管已有容器时要先停掉并改名旧容器（compose 不会自动认领
非本项目标签的容器）：

```bash
D=/share/CACHEDEV1_DATA/.qpkg/container-station/bin/docker
$D stop ai_fund_assistant-frontend ai_fund_assistant-backend
$D rename ai_fund_assistant-backend ai_fund_assistant-backend_old<旧SHA>
$D rename ai_fund_assistant-frontend ai_fund_assistant-frontend_old<旧SHA>
```

## 回滚

旧容器改名后仍在（`*_old<sha>`），旧镜像也保留：

```bash
D=/share/CACHEDEV1_DATA/.qpkg/container-station/bin/docker
cd /share/Container/AI_Fund_Assistant
$D stop ai_fund_assistant-backend ai_fund_assistant-frontend
$D rename ai_fund_assistant-backend ai_fund_assistant-backend_<失败SHA>
$D rename ai_fund_assistant-backend_old<旧SHA> ai_fund_assistant-backend
$D start ai_fund_assistant-backend
# frontend 同理；或直接 TAG=<旧SHA> compose ... up -d（镜像还在）
```

数据库在部署前会留一份 `data/fund_quant.db.before_deploy_<日期>`，回滚代码不自动回滚数据。

## 坑

- **GHCR 拉取不可用**：从 NAS 拉 `ghcr.io` 实测约 4 MB/分钟（729 MB 镜像要几小时），
  匿名 token 能取到 manifest 但下载极慢。走 NAS 本地构建。
- **`docker compose build` 不要用**：compose 会按 `docker-compose.yml` 生成
  `fund-quant-backend` 这类容器名与 `8000:8000` 端口映射，与线上不一致；构建也用
  `docker build` 显式打 tag。
- **`!override` 不能省**：compose 对 `ports` 是追加语义。
- **镜像清理**：`scripts/prune_images.sh`（默认每个镜像保留最近 2 个版本，在用的一律跳过）。
  2026-12-19 部署后 NAS 上有 38 个镜像 / 4 GB，其中 71% 可回收；清理脚本的匹配规则是
  `^(backend|frontend)$|/ai_fund_assistant/(backend|frontend)$`，本项目的
  `ai_fund_assistant-backend:<sha>` 不在其中，所以实际删不掉 —— 需要时手动
  `docker rmi` 指定旧 tag。
- **镜像里没有 git**：`APP_BUILD_SHA` 必须显式传，否则顶栏只显示纯版本号。

## 附录：`docker-compose.nas-run.yml`

```yaml
services:
  backend:
    image: ai_fund_assistant-backend:${TAG}
    container_name: ai_fund_assistant-backend
    restart: unless-stopped
    networks: [fund-quant-network]
    volumes:
      - /share/CACHEDEV1_DATA/Container/AI_Fund_Assistant/data:/app/data
      - /share/CACHEDEV1_DATA/Container/AI_Fund_Assistant/fund_name_cache.json:/app/fund_name_cache.json
    ports: ["32803:8000"]
    logging: { driver: json-file, options: { max-size: "10m", max-file: "10" } }

  frontend:
    image: ai_fund_assistant-frontend:${TAG}
    container_name: ai_fund_assistant-frontend
    restart: unless-stopped
    networks: [fund-quant-network]
    ports: ["32804:80"]
    depends_on:
      backend: { condition: service_healthy }
    logging: { driver: json-file, options: { max-size: "10m", max-file: "10" } }

networks:
  fund-quant-network:
    name: ai_fund_assistant_fund-quant-network
    external: true
```
