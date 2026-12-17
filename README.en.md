**English** | [简体中文](README.md)

# Colab GPU Studio

Generate images, H3 videos and ACE Music tracks with ComfyUI on your phone or desktop. Your server hosts the React frontend and FastAPI service. Google Colab supplies the GPU. The job queue keeps running after you close the browser.

This guide covers the default `main` branch. The `deploy` branch stays in sync with it. Use the current source for [quick deployment](#quick-deployment) or follow the [2 GB RAM / 20 GB disk VPS guide](deploy/README.md) (Chinese). Versions 0.3.1 and 0.3.0 at the end are historical upstream releases.

## Screenshots

![Gallery with images, a video, a shared music track and controls to share, download, rename and favorite each work](docs/screenshots/gallery-desktop.png)

These screenshots show a local offline demo with synthetic media, accounts and resource usage.

<details>
<summary>View the desktop workspace and smart retention settings</summary>

![Desktop sidebar grouped by image, video and music, with a Krea-2 + MOSS 1.3.0 prompt, machine selection and idle retention policy](docs/screenshots/create-desktop.png)

</details>

## Multi-user workspace

- The super administrator creates users, manages a shared pool of Google compute accounts and a common model and workflow catalog, and assigns accounts, CU budgets, runtime limits and concurrent instance limits per user. Administrators can review usage, request job cancellation and release idle instances.
- Each user has separate projects, assets, jobs, outputs and an instance workbench. Job history and workbench diagnostics redact HTTP(S) and WS(S) URLs. Manage access to the underlying Google accounts and Drive separately.
- Colab and Drive have separate authorizations. Connections survive server restarts and tokens can be refreshed. Administrators can reconnect an expired authorization individually. Disconnect an account or a single authorization. If revocation could affect other credentials on the same OAuth client, Studio disconnects locally only. Check the [remote revocation result](SECURITY.md#凭据与解绑).

## Creation and gallery

Switch between images, video and music in the grouped desktop sidebar. Mobile layouts adapt forms and navigation to smaller screens. Light and dark themes cover creation, jobs, the gallery and settings.

- Filter the gallery by generated works, uploads or both. Share, download, rename or favorite images, videos and tracks from their cards. Select multiple items to favorite or delete them together.
- Use the floating fullscreen control over the media in the viewer. Click an image or double-click a video to view it alone against a black background. Repeat the gesture to exit. You can also use an image as the first frame of a video.
- Music cards share a uniform width in a single column. The global mini player keeps playing as you navigate. For tracks with reusable settings, choose “Create in the same style” to return to the creation form.

## Jobs, compute and workflows

- **Choose a GPU.** Use the workflow default, try a list of machines automatically or request a specific GPU. Automatic retries cover allocation failures by default. Change the retry limit, include runtime failures or turn retries off. You can edit runtime settings before a manual retry. Reselect any deleted input assets.
- **Reuse instances.** Cache environments and weights on Drive and prewarm them on a CPU instance. The creation form defaults to smart retention with a 15-minute idle window for subsequent jobs. Idle time can still cost CU. You can choose release after completion and verify it in the instance center.
- **Manage history.** Archive or restore finished jobs, or confirm permanent deletion. Clear the current project’s archive in batches of up to 200 eligible jobs, skipping protected records. Optionally remove the generated works’ local records and cached files. Uploaded references, Drive files and the CU ledger remain intact.
- **Import workflows.** The wizard reads ComfyUI **API-format JSON** and walks you through model and parameter setup. Import blocks dangerous node types. Publication and execution check node allowlists. Manage built-in H3 style and motion LoRAs or upload your own to Drive.

## Public links and signed-out viewing

Choose Share on a gallery card or detail page to create a `/s/<token>` link for a generated or uploaded image, video or track. Links last **7 days** by default. Choose 24 hours, 7 days, 30 days or no expiry. Saving settings keeps an active URL and restarts its lifetime. Reset the link, revoke it manually or delete the asset to invalidate the old URL. Deleting only the job preserves the work and its link.

Anyone with the link can view the filename as the title, see the image or play the media, and read available lyrics without signing in. **Prompt visibility and the download button are off by default** and can be enabled independently. Media defaults to `inline`. Requests with `?download=1` return `403` when downloads are disabled. Playback still delivers the original bytes. Check filenames, lyrics and embedded metadata such as location before sharing.

| Signed-out playback on desktop | Mobile |
| :---: | :---: |
| ![Public desktop player with a record, seek bar, ACE Music credit and expanded lyrics](docs/screenshots/public-share-audio.png) | ![Public mobile page with the track title, player and full lyrics in a single column](docs/screenshots/public-share-mobile.png) |

<details>
<summary>View public link expiry and permissions</summary>

![Sharing dialog for a track with a seven-day link, downloads disabled and the prompt hidden](docs/screenshots/share-dialog-desktop.png)

</details>

### Five safeguards for public Drive access

Defaults are in [`.env.example`](.env.example). Concurrency limits, rate limits, shared cache fills and the circuit breaker apply per API process.

1. **Reserved capacity.** `LOCAL_DRIVE_STREAM_MAX_CONCURRENCY` defaults to 8 slots. Public requests can use up to `PUBLIC_SHARE_DRIVE_MAX_CONCURRENCY` (default 2), capped at half the total. A single slot is reserved for signed-in users. Public requests wait up to 3 seconds by default (`PUBLIC_SHARE_DRIVE_TIMEOUT_S`).
2. **Bounded rate limits.** `PUBLIC_SHARE_RATE_LIMIT_PER_MIN` allows 60 public requests per IP per minute by default. Actual Drive fetches have additional per-minute limits of 12 per IP (`PUBLIC_SHARE_DRIVE_IP_PER_MIN`) and 20 per link (`PUBLIC_SHARE_DRIVE_TOKEN_PER_MIN`). Excess requests receive `429`.
3. **One cache fill per asset.** With a bounded Drive cache, concurrent public requests share one download when refilling the same evicted file. `PUBLIC_SHARE_DRIVE_BACKFILL_MAX_MB` defaults to 64 MiB. Set it to 0 to disable refills. Studio reserves space first, evicts eligible older outputs if needed and verifies the file before caching it. Oversized files or failed reservations fall back to streaming.
4. **Public-only circuit breaker.** Studio pauses public Drive fetches after a Drive quota error or three consecutive upstream failures. The default cooldown is 60 seconds (`PUBLIC_SHARE_DRIVE_CIRCUIT_COOLDOWN_S`). Client disconnects, seeks that cancel a request and the default 300-second stream limit (`PUBLIC_SHARE_DRIVE_STREAM_MAX_SECONDS`) do not count as upstream failures.
5. **Privacy and seeking.** Public responses set `Referrer-Policy: no-referrer` and `X-Robots-Tag: noindex, nofollow, noarchive`. Media bypasses GZip to preserve `206 Partial Content` responses to `Range` requests.

**Reverse proxy and keys.** Use HTTPS and trust forwarded client IPs only from known proxies (`FORWARDED_ALLOW_IPS`). Disable or redact access logs for `/s/*` and `/api/public/shares/*`. Preserve `Range`, `If-Range`, `Content-Range`, `ETag` and `If-None-Match`. Avoid proxy compression of media and shared caching. Keep `ENCRYPTION_KEY` stable and backed up offline. Losing it prevents decryption of existing share links and OAuth credentials.

## VPS hot cache and Google Drive

With `GPU_STORAGE=drive`, `LOCAL_ARTIFACT_CACHE_MAX_MB` defaults to `0` in code (eviction disabled). The 2 GB / 20 GB setup script sets `4096` (4 GB) when unspecified. Above the limit, the watchdog evicts eligible local outputs with verified Drive copies in least recently used (LRU) order, targeting 80% of the limit by default. **Manually uploaded reference images are never evicted.** Allow extra disk space for uploads and protected files.

Previews and downloads automatically stream evicted works asynchronously from Drive in 64 KiB chunks. Single HTTP byte ranges receive `206` responses for seeking. Signed-in streaming does not refill the cache. Public links can trigger the refill described above. Keep the Drive originals and account authorization available.

<details>
<summary>View resource management and the instance center</summary>

![Resource settings showing the 4 GB hot cache limit, current usage, Drive archive count and a retained compute instance](docs/screenshots/settings-storage-desktop.png)

</details>

## Built-in Workflows

A fresh install enables only the offline `demo-mock` workflow. It makes no Google calls and costs no CU. Real workflows start as drafts. The activation wizard guides administrators through validation, license confirmation, weight locking, a real GPU smoke test and publication. **Real smoke tests and generation can cost CU.** Check budgets first.

| Workflow | Version | Recommended GPU | Description |
|---|---|---|---|
| `krea2-moss-dual-t2i` | 1.0.0 / 1.1.1 / 1.3.0 | T4 HighRAM | Original dual sampling in 1.0.0, four public LoRAs in 1.1.1, and MJ-enhanced dual sampling with six public LoRAs, conditioning balance and five style presets in 1.3.0 |
| `moss-image-sft-t2i` | 1.0.0 | T4 | Single-image text-to-image generation with OpenMOSS |
| `minimax-h3-i2v` | 1.1.0 | L4 | Generate a short video with audio from a first frame and an optional last frame, with an 8-step acceleration LoRA |
| `minimax-h3-ref2v` | 1.4.0 | L4 | Generate video with audio from up to 6 reference images; choose 4-step, 8-step, refinement, or 20-step modes, with a seamless anime VAE |
| `ace-music-v1-flash` | 1.0.0 | L4 standard, T4 compatible | Generate songs or instrumentals up to 10 minutes long from a style description and optional lyrics |

See the [built-in workflow guide](docs/BUILTIN_WORKFLOWS.md) for details and activation steps.

### ACE Music V1 Flash

Powered by [ACE Music](https://acemusic.ai)

Describe the style, instruments and rhythm in `caption`. Enter the words in `lyrics`. For an instrumental, leave the lyrics blank or enter `[Instrumental]`. The duration limit defaults to 120 seconds and accepts 10 to 600 seconds. The model determines the actual length. Export as MP3 (default), lossless FLAC or PCM WAV. For multiple tracks, submit a batch with one job per track.

Before activation, review the [ACE Music community license](https://huggingface.co/ACE-Music/ACE-Music-V1-Flash/blob/main/LICENSE), particularly the terms on commercial use, hosted services, voice imitation and model training. Keep a visible, clickable [ACE Music](https://acemusic.ai) credit in music creation and playback interfaces.

ACE Music v1 Flash is licensed under the ACE Music v1 Flash Community License Agreement, Copyright © 2026 TimeDomain, Inc. All Rights Reserved.

<details>
<summary>View the ACE Music V1 Flash editor</summary>

![Music editor with a style description, Chinese lyrics, track duration and MP3, WAV and FLAC output options](docs/screenshots/music-create-desktop.png)

</details>

## Quick Deployment

### VPS with 2 GB RAM and 20 GB disk

The [one-step setup script](deploy/setup_vps_2g20g.sh) uses the [2 GB / 20 GB Compose template](deploy/docker-compose.2g20g.yml) to limit container memory and rotate logs. **New configurations enable real GPU access and Drive.** Review the [deployment guide](deploy/README.md) first for rates, budgets, swap and Docker cleanup. Replace the example domain with your own.

```bash
git clone https://github.com/wizardmly/colab-gpu-studio.git
cd colab-gpu-studio
sudo bash deploy/setup_vps_2g20g.sh https://studio.example.com
```

### Standard Docker deployment

Install Docker, Docker Compose and `uv`. Run these commands at the repository root. Replace the example domain with your HTTPS URL or use `http://127.0.0.1:8788` locally.

```bash
uv run python scripts/init_env.py --site-url https://studio.example.com
cp docker-compose.example.yml docker-compose.yml
docker compose up -d --build
```

The service binds to `127.0.0.1:8788` by default. Use Caddy or Nginx with HTTPS for public access. Back up `.env`, `docker-compose.yml` and the `studio-data` volume before upgrading. Running `docker compose down -v` deletes the data volume.

### Run locally

Requires Python 3.11+, `uv`, Node.js (22 recommended) and npm.

```bash
uv sync --extra test
uv run python scripts/init_env.py --site-url http://127.0.0.1:8788
npm --prefix web ci
npm --prefix web run build

# Terminal 1: Start the Web API
uv run --env-file .env uvicorn app.main:app --app-dir api --host 127.0.0.1 --port 8788 --no-access-log

# Terminal 2: Start the task queue worker
uv run --env-file .env python -m app.worker worker

# Terminal 3: Start the timeout-cleanup watchdog
uv run --env-file .env python -m app.worker watchdog
```

After startup, open `http://127.0.0.1:8788`. Sign in with `STUDIO_ADMIN_USERNAME` (default `admin`) and the initial `STUDIO_PASSWORD` from `.env`.

## How Do I Connect My Own Google Colab Account to Run Real Models?

The standard initializer sets `GPU_REAL_ENABLED=0`. **The 2 GB / 20 GB setup script enables real GPU access when it creates a new configuration.** Check the estimated rate and budgets before use.

1. **Connect Google OAuth**: Follow the [Google OAuth and Drive setup guide](docs/OAUTH_SETUP.md), import your Google Cloud Web client JSON in the web settings, and connect Colab and Drive separately.
2. **Enable built-in workflows or import new ones**: Refer to the [built-in workflow guide](docs/BUILTIN_WORKFLOWS.md) and the [model and workflow review process](docs/WORKFLOW_REVIEW.md). Set `GPU_REAL_ENABLED=1`, configure budget limits, and review and enable the workflows.

## API Documentation

See the [Chinese API guide](docs/API调用文档.md) for authentication, asset uploads, jobs and batches, polling, downloads, and retries, with a [Python client example](docs/examples/studio_api_example.py). The guide targets 0.1.31-dev.8; its verification scope is documented.

## Development and Testing

Install dependencies with `uv sync --extra test` and `npm --prefix web ci` first. The `test:contract` script includes frontend unit tests. In Windows PowerShell, use `npm.cmd` in place of `npm` if needed.

```bash
uv run pytest -q
uv run ruff check api tests migrations
npm --prefix web run typecheck
npm --prefix web run test:contract
npm --prefix web run build
```

### Offline acceptance checks

After installing dependencies, point `OFFLINE_CHROMIUM` at your local Chromium executable and run `uv run python scripts/verify_offline.py`. The script isolates service configuration, runs Ruff (`api tests`), backend tests, frontend contract tests and a build. It starts and stops two temporary Mock servers on `127.0.0.1` to test batches, failure retries and long lists. Logs and network audits go to `docs/offline-evidence/`. The script writes `verification-run.json` only after all checks pass.

Dependency installation accesses package registries. Acceptance checks prohibit real Colab, OAuth, Drive and GPU calls. They cannot verify cloud credentials, model availability or resource release. See the [security notes](SECURITY.md).

## Security, licenses and community

- Keep `.env`, databases, Google OAuth client JSON and service tokens private. Give each member a separate account and restrict administrator access to trusted operators. The UI estimates CU usage. Check Google Colab for actual charges.
- The code is licensed under [GNU AGPL-3.0](LICENSE). When serving a modified version over a network, offer users its complete corresponding source. ComfyUI, third-party nodes, model weights and LoRAs retain their own licenses. The repository contains no model weights.
- Issues and pull requests are welcome. Discuss workflows on [LINUX DO](https://linux.do).

## Historical upstream releases and UI demo

The upstream releases below include Windows, Linux, macOS and Android Termux downloads and `SHA256SUMS.txt`.

- [0.3.1 downloads](https://github.com/TizenryA/colab-gpu-studio/releases/tag/v0.3.1) · [Release notes](docs/RELEASE_NOTES_0.3.1.md) · Fixes for job states, instance cleanup, offline previews and schema creation at first startup.
- [0.3.0 downloads](https://github.com/TizenryA/colab-gpu-studio/releases/tag/v0.3.0) · [Release notes](docs/RELEASE_NOTES_0.3.0.md) · Improvements to GPU identification, account binding and lease cleanup.

The [read-only demo](https://gpu-colab-studio-demo.tizenry.tech) (public passcode `demo-readonly`) uses the 0.1.31-dev.8 frontend and separate Mock data without Google or a real GPU. See the [demo notes and screenshots](docs/DEMO.md).
