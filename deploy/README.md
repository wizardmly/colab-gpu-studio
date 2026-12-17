# 2 GB 内存 / 20 GB 磁盘 VPS 部署与升级

默认分支 `main` 包含完整的多用户工作台和部署脚本，`deploy` 与之保持同步。超级管理员分配共享 Google 账号与算力配额，每个用户有独立项目、作品和实例工作台。请从同一提交构建前端、API、worker 和 watchdog。

## 一、同步与升级

以下命令适用于跟踪 `origin/main` 的 `main` 工作区。先用 `git status -sb` 检查分支与本地修改，记录当前提交，备份 `.env`、`docker-compose.yml` 和 `studio-data` 数据卷。暂停新任务，等实例释放后再重建。旧的 `deploy` 检出若无法快进，请先核对历史差异和本地改动，避免覆盖配置或数据。

[旧上游同步脚本](sync_upstream.sh) 假设 `main` 能快进到上游，且会切换并推送 `main` 和 `deploy`，不会运行测试。日常部署无需运行它。引入上游变更时，请在独立分支审查并按[开发与测试](../README.md#开发与测试)验证。

```bash
cd ~/colab-gpu-studio
git status -sb
git rev-parse HEAD
git pull --ff-only origin main
sudo bash deploy/setup_vps_2g20g.sh
```

更新脚本保留已有的 `.env` 配置和 `docker-compose.yml`，缺少热缓存上限时会补写默认值。升级时对照 [Compose 模板](docker-compose.2g20g.yml) 和 [初始化脚本](setup_vps_2g20g.sh) 手动合并必要的配置变化。快进失败时先检查分支差异，保留本地修改。

### 4GB 本地热缓存 + Google Drive 按需流式回源

首次部署或升级时，脚本仅在 `.env` 未设置上限时写入 `LOCAL_ARTIFACT_CACHE_MAX_MB=4096`。在 `GPU_STORAGE=drive` 下，缓存超过上限后，watchdog 优先移除近期最少访问、已有云盘副本且符合清理条件的生成作品本地文件，目标为上限的 80%（可用 `LOCAL_ARTIFACT_CACHE_TARGET_MB` 调整）。这不是磁盘硬配额，受保护的作品和上传素材仍会占用空间。

登录用户预览、下载已淘汰作品时，服务从 Drive 以 64 KiB 分块异步读取，支持单段 HTTP Range（206），不自动回填。请保留云盘文件和账号授权。手工上传的参考图不参与 LRU 淘汰。

每个 API 进程默认最多同时回源 8 路（`LOCAL_DRIVE_STREAM_MAX_CONCURRENCY`），其中公网默认最多 2 路。启用有上限的 Drive 缓存后，公开分享默认对不超过 64 MiB 的已淘汰作品合并并发回填，先为文件预留空间，必要时淘汰符合条件的旧成品。设置 `PUBLIC_SHARE_DRIVE_BACKFILL_MAX_MB=0` 可单独关闭公网回填。其他 `PUBLIC_SHARE_*` 设置见[五层公网回源防护](../README.md#五层公网回源防护)。

要停用淘汰，在升级前将 `LOCAL_ARTIFACT_CACHE_MAX_MB=0` 写入 `.env`。运行中修改后执行 `docker compose up -d` 更新容器。此设置不会恢复已归档文件，也不影响独立的孤儿文件清理。其他参数见 [环境变量示例](../.env.example)。

## 二、首次部署

先在 Google Colab 核对目标账号的可用算力与余额。具体机型、可用性和计费以 Google 为准。

### 1. 在 VPS 上安装 Docker 与 Caddy，并拉取默认分支 `main`
以 Ubuntu 22.04 / 24.04 为例（先将你的域名 `A` 记录解析到这台 VPS 的公网 IP）：
```bash
# 安装 Docker 与 Caddy
curl -fsSL https://get.docker.com | sh
sudo apt-get update && sudo apt-get install -y caddy git

# 克隆默认分支 main
git clone https://github.com/wizardmly/colab-gpu-studio.git ~/colab-gpu-studio
cd ~/colab-gpu-studio
```

### 2. 一键初始化环境、Swap、容器并自动清理构建垃圾
```bash
sudo bash deploy/setup_vps_2g20g.sh https://你的域名
```
首次运行前请确认以下行为。

- 以 root 运行且没有活动 Swap 和现有 `/swapfile` 时，脚本会创建 1536 MiB 交换文件并写入 `/etc/fstab`。
- **首次创建 `.env` 时开启真实算力**，包括 `GPU_REAL_ENABLED=1`、`GPU_STORAGE=drive`、`GPU_REAL_RETENTION_VERIFIED=1` 和 `GPU_MAX_RUNTIME_MINUTES=60`。脚本预填的估算费率与预算需要按实际账号核对。若需离线起步，请先按[常规初始化步骤](../README.md#快速部署)生成关闭真实算力的 `.env`。
- 低内存模板为 API、worker、watchdog 分别设置 `640m`、`640m`、`256m` 的内存上限，每个容器最多保留 3 个 `10m` 日志文件。API 默认绑定 `127.0.0.1:8788`。自定义网桥或代理时，核对 `STUDIO_SUBNET` 和 `FORWARDED_ALLOW_IPS`，只信任实际代理来源。
- 脚本构建并启动三个容器，等待健康检查，随后执行 `docker image prune -f` 和 `docker builder prune -af`。这会清理宿主机的悬空镜像及未使用的构建缓存，可能影响其他项目的构建速度。

在安全终端查看 `.env` 中的初始管理员用户名 `STUDIO_ADMIN_USERNAME` 和密码 `STUDIO_PASSWORD`，离线备份 `ENCRYPTION_KEY`。不要把这些值粘贴到日志或公开讨论中。

### 3. 配置 Caddy 自动 HTTPS
参考 `deploy/Caddyfile.example` 写入 `/etc/caddy/Caddyfile`：
```bash
sudo tee /etc/caddy/Caddyfile >/dev/null <<'EOF'
你的域名 {
    @compressible not path /api/public/shares/*/media /api/assets/*
    encode @compressible zstd gzip
    # 允许 256 MiB 文件及 1 MiB 表单开销
    request_body {
        max_size 270MB
    }
    reverse_proxy 127.0.0.1:8788
}
EOF
sudo systemctl reload caddy
```

若启用代理访问日志，请排除或脱敏 `/s/*` 和 `/api/public/shares/*`，避免记录链接令牌。不要共享缓存媒体响应，保留 Range 与缓存校验头。保持 `ENCRYPTION_KEY` 稳定，避免已有链接和 Google 凭据无法解密。

### 4. 网页端绑定 Google OAuth 与启用工作流
1. 在 [Google Cloud Console](https://console.cloud.google.com/) 启用 **Google Drive API**，在 OAuth 同意屏幕添加 `https://www.googleapis.com/auth/colaboratory` 和 `https://www.googleapis.com/auth/drive.file` 两个 Scope（Testing 模式下将目标邮箱加入 Test users）。
2. 创建 **Web 应用** OAuth 客户端：
   - 已获授权的 JavaScript 来源：`https://你的域名`
   - 已获授权的重定向 URI：`https://你的域名/api/gpu/auth/google/callback`
   - 下载客户端 JSON。
3. 以超级管理员身份登录，在设置中导入客户端 JSON，连接 Colab 和 Drive，检查 GPU 申请资格。可用资格不保证即时分配。
4. 按[工作流说明](../docs/BUILTIN_WORKFLOWS.md)启用所需的图片、视频或音乐工作流。真实冒烟可能产生费用。为成员创建独立用户并分配账号、预算和并发上限。
5. 定期检查磁盘与实例状态。清理前先验证远端副本可用并备份数据。删除原始参考图后，历史任务重试可能需要重新选择素材。解绑账号时请核对[远端撤销结果](../SECURITY.md#凭据与解绑)。
