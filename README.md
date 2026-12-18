**简体中文** | [English](README.en.md)

# Colab GPU Studio

在手机或电脑上用 ComfyUI 生成图片、H3 视频和 ACE Music 音乐。React 前端和 FastAPI 服务运行在自己的服务器上，Google Colab 提供 GPU。任务提交后由后台队列执行，关掉浏览器也能继续运行。

本文以默认分支 `main` 为准，`deploy` 分支与其保持同步。请使用当前源码进行[快速部署](#快速部署)，或按 [2 GB 内存 / 20 GB 磁盘 VPS 指南](deploy/README.md) 安装。文末的 0.3.1 和 0.3.0 是上游历史版本。

## 界面预览

![作品库中的图片、视频和已分享的音乐卡片，以及分享、下载、重命名和收藏操作](docs/screenshots/gallery-desktop.png)

截图来自本地离线演示，作品、账号和资源用量均为合成示例。

<details>
<summary>查看桌面创作工作台与智能保留设置</summary>

![桌面工作台左侧按图片、视频和音乐分组，右侧显示 Krea-2 + MOSS 1.3.0 的提示词、机器分配与空闲保留策略](docs/screenshots/create-desktop.png)

</details>

## 多用户工作台

- 超级管理员创建用户，维护共享 Google 算力账号池、模型和工作流目录，按用户分配可用账号、CU 预算、运行时长和并发实例上限。管理员可以查看用量、请求停止任务并释放空闲实例。
- 项目、素材、任务、作品与实例工作台按用户隔离。任务历史和工作台诊断日志会脱敏 HTTP(S) 与 WS(S) URL。共享 Google 账号和 Drive 的访问权限仍需单独管理。
- Colab 与 Drive 分别授权，服务重启后可恢复连接并刷新令牌。授权失效时，管理员可单独重连。解绑按账号或单项授权处理，若远端撤销可能影响同一 OAuth 客户端的其他凭据，则只在本地解绑。请核对[远端撤销结果](SECURITY.md#凭据与解绑)。

## 创作与作品库

桌面端在左侧分组导航中切换图片、视频和音乐，手机端使用适配小屏的表单与导航。创作、任务、作品库和设置均支持浅色与深色主题。

- 在作品库切换「生成作品」「上传素材」或「全部」。图片、视频和音乐卡片都能分享、下载、重命名和收藏，多选后可批量收藏或删除。
- 在大图查看器中，用画面上的悬浮按钮切换全屏。单击图片或双击视频，可在纯黑背景上单独查看媒体，再次操作即可退出。还可把图片作为视频首帧继续创作。
- 音乐采用单列等宽卡片。全局迷你播放器支持跨页面播放，有可复用参数的曲目可点「同风格再创作」返回创作页。

## 任务、算力与工作流

- **选择 GPU**。沿用工作流规格、按列表自动尝试或指定机型。默认仅在申请失败时自动重试，可调整上限、纳入运行异常或关闭重试。手动重试前可修改运行参数，已删除的输入素材需重新选择。
- **复用实例**。可在 Drive 缓存环境和权重，用 CPU 实例预热。创作页默认智能保留，空闲窗口为 15 分钟，方便后续任务复用。空闲仍可能消耗 CU，也可选任务结束后释放，并在实例中心确认结果。
- **清理队列**。已结束的任务可归档、恢复或二次确认后永久删除。「清空已归档」每次最多删除当前项目的 200 条可删记录，跳过受保护任务。可同时移除生成作品的本站记录与本地缓存，上传的参考素材、Drive 文件与 CU 账本保留。
- **导入工作流**。向导解析 ComfyUI **API 格式 JSON**，引导配置模型与参数。导入时拦截危险节点，发布和执行时检查节点白名单。H3 视频支持管理内置及上传到 Drive 的风格、动作 LoRA。

### Google 余额与 CU 预算

- 管理员在「设置 → Google 账号设置」保存各账号日、月预算，或刷新 Google 余额。在「算力用量」修改全局预算，选择「沿用环境配置」可恢复对应的 `GPU_DAILY_UNITS` / `GPU_MONTHLY_UNITS`。网页设置保存在数据库，API、worker 和 watchdog 在下一次检查读取。
- 日、月分别滚动统计最近 24 小时、31 天。0 禁止新增消耗，「不限额」只取消所选层级和周期的限制。旧账号缺日预算时仍禁止分配，未设月预算时仍无账号月限制。账号池跨用户累计，个人有效配额受全局上限约束。任务和实例两套统计分别计入预留，不相加。单任务、并发与共享余额保护仍生效。
- worker 每分钟尝试采集，API 和 worker 须共享数据目录及数据库。自动与手动刷新共用 45 秒冷却，超过 3 分钟标为过期，采集失败保留上次成功值。`GPU_CCU_SAMPLING=0` 或离线测试模式关闭采集。CLI 隧道取 `/tun/m/ccu-info`，Web OAuth 取 `/v1beta/subscription`。
- 任务绑定账号后与结束时独立取样。余额差仅供对账，不能替代 Google 账单。重叠、共享、缺样或余额增加时不推算实扣，未结束任务需等待结算。

## 公开分享与免登录视听

在生成作品或上传素材的卡片、详情页点「分享」，为图片、视频或音乐创建 `/s/<token>` 链接。默认 **7 天**有效，可选 24 小时、7 天、30 天或永久。保存设置会保留有效链接并从保存时重新计时。重置链接、手动撤销或删除素材会使旧链接失效。只删任务、保留作品时，分享仍有效。

拿到链接的人无需登录即可查看以文件名为标题的页面，浏览图片、播放音视频并阅读已有歌词。**提示词和下载按钮默认关闭**，可分别开启。媒体默认以 `inline` 返回，未开放下载时请求 `?download=1` 会收到 `403`。播放仍会传输原文件字节，请先检查文件名、歌词及文件内嵌的位置等元数据。

| 免登录试听 · 桌面端 | 手机端 |
| :---: | :---: |
| ![桌面端公开试听页，显示唱片、播放进度、ACE Music 署名和展开的歌词](docs/screenshots/public-share-audio.png) | ![手机端公开试听页，单栏显示曲名、播放器和完整歌词](docs/screenshots/public-share-mobile.png) |

<details>
<summary>查看公开链接的有效期和访问权限</summary>

![音乐作品的公开分享弹窗，链接有效期为 7 天，允许下载和展示提示词均未勾选](docs/screenshots/share-dialog-desktop.png)

</details>

### 五层公网回源防护

以下默认值见 [`.env.example`](.env.example)。并发、限流、回填合并与熔断均按 API 进程生效。

1. **独立并发额度**。`LOCAL_DRIVE_STREAM_MAX_CONCURRENCY` 默认 8 路，公网子额度 `PUBLIC_SHARE_DRIVE_MAX_CONCURRENCY` 默认 2 路，最多占总数的一半。仅有 1 路时留给登录用户。公网等待槽位默认最多 3 秒（`PUBLIC_SHARE_DRIVE_TIMEOUT_S`）。
2. **有界限流**。`PUBLIC_SHARE_RATE_LIMIT_PER_MIN` 默认每 IP 每分钟允许 60 次公开请求。实际 Drive 回源另按 IP 和分享链接分别计数，`PUBLIC_SHARE_DRIVE_IP_PER_MIN` 默认 12，`PUBLIC_SHARE_DRIVE_TOKEN_PER_MIN` 默认 20。超限返回 `429`。
3. **合并回填**。启用有上限的 Drive 热缓存后，公网对同一已淘汰文件的并发回填只发起一次下载。`PUBLIC_SHARE_DRIVE_BACKFILL_MAX_MB` 默认 64 MiB，设为 0 可关闭。回填前预留空间，必要时淘汰符合条件的旧成品，校验通过后才写入缓存。文件过大或无法预留空间时改为流式读取。
4. **公网专属熔断**。遇到 Drive 配额限制或连续三次上游故障时，暂停公网回源，默认冷却 60 秒（`PUBLIC_SHARE_DRIVE_CIRCUIT_COOLDOWN_S`）。客户端断连、拖动进度条取消旧请求或达到默认 300 秒的流时限（`PUBLIC_SHARE_DRIVE_STREAM_MAX_SECONDS`）不计为上游故障。
5. **隐私与分段播放**。公开响应设置 `Referrer-Policy: no-referrer` 和 `X-Robots-Tag: noindex, nofollow, noarchive`。媒体绕过 GZip，保留 `Range` 请求的 `206 Partial Content` 响应。

**反向代理与密钥**。使用 HTTPS，仅信任已知代理转发的客户端 IP（`FORWARDED_ALLOW_IPS`）。关闭或脱敏 `/s/*` 和 `/api/public/shares/*` 的访问日志，保留 `Range`、`If-Range`、`Content-Range`、`ETag` 和 `If-None-Match`，避免代理压缩媒体或共享缓存。保持 `ENCRYPTION_KEY` 稳定并离线备份，丢失后无法解密已有分享链接和 OAuth 凭据。

## VPS 热缓存与 Google Drive

在 `GPU_STORAGE=drive` 下，`LOCAL_ARTIFACT_CACHE_MAX_MB` 的代码默认值为 `0`（关闭淘汰）。2G20G 安装脚本在未设置时写入 `4096`（4 GB）。超限后，watchdog 按最近最少使用（LRU）顺序淘汰已有可验证 Drive 副本且符合清理条件的本地成品，默认目标为上限的 80%。**手工上传的参考图始终不参与淘汰**，请为上传素材和受保护文件另留空间。

已淘汰作品在预览或下载时自动从 Drive 以 64 KiB 分块异步读取，支持单段 HTTP Range 请求和 `206` 响应，方便拖动播放进度。登录用户的流式读取不自动回填，公开分享按上述条件尝试回填。请保留 Drive 原件和有效授权。

<details>
<summary>查看资源管理与实例中心</summary>

![资源管理页显示 4 GB 本地热缓存上限、当前用量、云盘归档数和保留中的算力实例](docs/screenshots/settings-storage-desktop.png)

</details>

## 内置工作流一览

首次安装仅启用 `demo-mock` 离线演示，不连接 Google，也不消耗 CU。真实工作流以草稿形式提供。管理员在「一键启用」向导中依次完成校验、许可确认、权重锁定、真实 GPU 冒烟和发布。**真实冒烟与生成可能消耗 CU**，请先检查预算。

| 工作流 | 版本 | 推荐显卡 | 说明 |
|---|---|---|---|
| `krea2-moss-dual-t2i` | 1.0.0 / 1.1.1 / 1.3.0 | T4 HighRAM | 1.0.0 纯双采；1.1.1 串联 4 支公开 LoRA；1.3.0 MJ 增强双采（6 支公开胶片/MJ/质感 LoRA + 条件平衡 + 5 档风格一键切换） |
| `moss-image-sft-t2i` | 1.0.0 | T4 | OpenMOSS 单张文生图 |
| `minimax-h3-i2v` | 1.1.0 | L4 | 首帧（可选尾帧）生成有声短视频，带 8 步加速 LoRA |
| `minimax-h3-ref2v` | 1.4.0 | L4 | 最多 6 张参考图生成有声视频，可选 4步/8步/精修/20步 与二次元无缝 VAE |
| `ace-music-v1-flash` | 1.0.0 | L4 标准内存，兼容 T4 | 根据风格描述和可选歌词生成歌曲或纯音乐，最长 10 分钟 |

详细说明与启用步骤见 [内置工作流说明](docs/BUILTIN_WORKFLOWS.md)。

### ACE Music V1 Flash 音乐生成

Powered by [ACE Music](https://acemusic.ai)

在 `caption` 中描述曲风、乐器和节奏，在 `lyrics` 中填写歌词。生成纯音乐时，歌词可留空或填写 `[Instrumental]`。时长上限默认 120 秒，可设为 10 到 600 秒，实际时长由模型决定。默认导出 MP3，也可选无损 FLAC 或 WAV。每个任务只生成一首，多首请分成多个任务批量提交。

启用前请阅读 [ACE Music 社区许可](https://huggingface.co/ACE-Music/ACE-Music-V1-Flash/blob/main/LICENSE)，特别留意商业使用、对外托管、声音模仿和模型训练的限制。部署或改造创作、播放界面时，请保留清晰可点击的 [ACE Music](https://acemusic.ai) 署名。

ACE Music v1 Flash is licensed under the ACE Music v1 Flash Community License Agreement, Copyright © 2026 TimeDomain, Inc. All Rights Reserved.

<details>
<summary>查看 ACE Music V1 Flash 创作页</summary>

![音乐创作页中的曲风描述、中文歌词、歌曲时长和 MP3、WAV、FLAC 输出选项](docs/screenshots/music-create-desktop.png)

</details>

## 快速部署

### 2 GB 内存 / 20 GB 磁盘 VPS

[一键部署脚本](deploy/setup_vps_2g20g.sh) 使用 [2G20G Compose 模板](deploy/docker-compose.2g20g.yml) 限制容器内存并轮转日志。**首次生成配置会启用真实 GPU 和 Drive**。请先阅读[部署指南](deploy/README.md)，确认费率、预算、Swap 和 Docker 清理行为，并将示例域名替换为自己的域名。

```bash
git clone https://github.com/wizardmly/colab-gpu-studio.git
cd colab-gpu-studio
sudo bash deploy/setup_vps_2g20g.sh https://studio.example.com
```

### 常规 Docker 部署

安装 Docker、Docker Compose 和 `uv`，在仓库根目录运行以下命令。请把示例域名换成自己的 HTTPS 地址，或在本地用 `http://127.0.0.1:8788`。

```bash
uv run python scripts/init_env.py --site-url https://studio.example.com
cp docker-compose.example.yml docker-compose.yml
docker compose up -d --build
```

服务默认绑定 `127.0.0.1:8788`。公网访问请通过 Caddy 或 Nginx 配置 HTTPS。升级前备份 `.env`、`docker-compose.yml` 和 `studio-data` 卷。`docker compose down -v` 会删除数据卷。

### 本地运行

需要 Python 3.11+、`uv`、Node.js（建议 22）和 npm。

```bash
uv sync --extra test
uv run python scripts/init_env.py --site-url http://127.0.0.1:8788
npm --prefix web ci
npm --prefix web run build

# 终端 1：启动 Web API
uv run --env-file .env uvicorn app.main:app --app-dir api --host 127.0.0.1 --port 8788 --no-access-log

# 终端 2：启动任务队列 Worker
uv run --env-file .env python -m app.worker worker

# 终端 3：启动超时清理看门狗 Watchdog
uv run --env-file .env python -m app.worker watchdog
```

启动后打开 `http://127.0.0.1:8788`，使用 `.env` 中的 `STUDIO_ADMIN_USERNAME`（默认 `admin`）和初始密码 `STUDIO_PASSWORD` 登录。

## 怎么接自己的 Google Colab 跑真实模型？

常规初始化脚本默认关闭真实 GPU（`GPU_REAL_ENABLED=0`）。**2G20G 脚本首次创建配置时会开启真实 GPU**，请先核对估算费率和预算。

1. **绑定 Google OAuth**：按 [Google OAuth 与 Drive 配置](docs/OAUTH_SETUP.md) 在网页设置里导入你的 Google Cloud Web 客户端 JSON，分别点击连接 Colab 和 Drive。
2. **启用内置工作流或导入新工作流**：参考 [内置工作流说明](docs/BUILTIN_WORKFLOWS.md) 和 [模型与工作流审查流程](docs/WORKFLOW_REVIEW.md)，开启 `GPU_REAL_ENABLED=1`、填好预算限额，审核并启用工作流。

## API 调用文档

[中文 API 调用文档](docs/API调用文档.md)：鉴权、素材上传、单任务与批次生成、进度查询、下载和重试，附 [Python 调用示例](docs/examples/studio_api_example.py)。按 0.1.31-dev.8 源码核对，验证范围见文档。

## 开发与测试

先运行 `uv sync --extra test` 和 `npm --prefix web ci` 安装依赖。`test:contract` 包含前端单元测试。Windows PowerShell 中可将 `npm` 换为 `npm.cmd`。

```bash
uv run pytest -q
uv run ruff check api tests migrations
npm --prefix web run typecheck
npm --prefix web run test:contract
npm --prefix web run build
```

### 离线验收

安装依赖后，将 `OFFLINE_CHROMIUM` 指向本机 Chromium 可执行文件，运行 `uv run python scripts/verify_offline.py`。脚本隔离业务配置，执行 Ruff（`api tests`）、后端测试、前端契约测试和构建，并启动和关闭两套 `127.0.0.1` 临时 Mock 服务，检查批次、失败重试和长列表。日志与网络审计写入 `docs/offline-evidence/`，全部通过后才生成 `verification-run.json`。

安装依赖需要访问软件包仓库。验收阶段禁止真实 Colab、OAuth、Drive 和 GPU 调用，无法据此确认云端凭据、模型或资源释放状态。详见[安全说明](SECURITY.md)。

## 安全、许可与社区

- 不要公开 `.env`、数据库、Google OAuth 客户端 JSON 或服务令牌。每位成员使用独立账户，仅向可信人员开放管理权限。页面显示的 CU 为估算值，实际扣费以 Google Colab 为准。
- 项目代码采用 [GNU AGPL-3.0](LICENSE)。通过网络提供修改后的服务时，应向用户提供对应的完整源代码。ComfyUI、第三方节点、模型权重和 LoRA 各自遵循原许可，仓库不含模型权重。
- 欢迎提交 Issue、PR 或在 [LINUX DO](https://linux.do) 交流工作流。

## 上游历史版本与界面演示

以下是上游历史发布包。各版本的 Release 附件提供 Windows、Linux、macOS 和 Android Termux 下载及 `SHA256SUMS.txt`。

- [0.3.1 下载](https://github.com/TizenryA/colab-gpu-studio/releases/tag/v0.3.1) · [更新说明](docs/RELEASE_NOTES_0.3.1.md) · 修复任务状态、实例收尾、离线预览和首次启动建表冲突。
- [0.3.0 下载](https://github.com/TizenryA/colab-gpu-studio/releases/tag/v0.3.0) · [更新说明](docs/RELEASE_NOTES_0.3.0.md) · 改进实际 GPU 识别、账号绑定与租约清理。

[只读演示站](https://gpu-colab-studio-demo.tizenry.tech)（公开密码 `demo-readonly`）使用 0.1.31-dev.8 前端和独立 Mock 数据，不连接 Google 或真实 GPU。见[演示说明与截图](docs/DEMO.md)。
