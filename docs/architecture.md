# Architecture

Social Autopilot is two small things glued together: **n8n** (scheduler and webhook receiver) and **editing-hermes** (a single FastAPI service that does the actual work). Publishing is delegated to **Postiz**.

```mermaid
flowchart TB
    subgraph VPS["VPS (Docker, network autopilot-edge)"]
        CADDY["Caddy (HTTPS 80/443)"]
        N8N["n8n<br/>Autopilot 1: cron 09:00<br/>Autopilot 2: Telegram webhook"]
        HER["editing-hermes<br/>FastAPI + ffmpeg + yt-dlp<br/>SQLite state.db"]
        PZ["Postiz + Postgres + Redis + Temporal"]
        FS[("media/<br/>input, da_editare, pronti,<br/>pubblicati, scartati, musica")]
    end
    TG["Telegram group"] <--> CADDY
    CADDY --> N8N
    CADDY --> PZ
    N8N -->|HTTP| HER
    HER --- FS
    HER -->|rclone, read-only| GD["Google Drive<br/>videos + Docs link-video/link-song"]
    HER -->|yt-dlp + cookies| YT1["YouTube (sources, songs)"]
    HER -->|Responses API| OAI["OpenAI"]
    HER -->|Bot API| TG
    HER -->|Public API| PZ
    PZ --> YT2["YouTube channel"]
```

## Components

| Component | Role |
|---|---|
| `n8n/workflows/autopilot-1-produzione.json` | Cron 09:00 (Europe/Rome): `/sync-drive` -> `/produce {count: 2}` -> split -> `/texts` -> `/notify`. |
| `n8n/workflows/autopilot-2-telegram.json` | Telegram webhook -> `/telegram/handle` with the webhook secret header. All logic lives in the service, n8n stays a pipe. |
| `editing-hermes/app.py` | The whole service. State in SQLite (`videos`, `sources`, `links`, `songs`). |
| Postiz | Self-hosted publisher with OAuth to the social networks. The service talks to its Public API. |

The service has no public port; n8n reaches it by container name on the shared network.

## Service endpoints

| Endpoint | What it does |
|---|---|
| `POST /sync-drive` | Copies new videos from the Drive folder (rclone, read-only), reads the Docs `link-video` and `link-song`, downloads new songs. |
| `POST /produce {count}` | For each clip: choose a source, pick a window, render, run the gate (retry on other windows), store in SQLite. |
| `POST /texts {id}` | Title / description / hashtags in English, JSON-schema output, avoids the last 30 titles. |
| `POST /notify {id}` | Sends the preview and the Approve / Discard buttons to Telegram. |
| `POST /telegram/handle` | Handles `/lancia`, `/chatid`, and the button callbacks (first click wins). |
| `POST /regenerate {id}` | New variant of a discarded clip (max `REGEN_MAX` per chain). |
| `POST /schedule {id}` | Approved clip -> Postiz (now or next slot), with a fail-safe on privacy/mode values. |
| `GET /health`, `GET /videos` | Status (secrets reported as set / not set only) and listing. |

## Moment selection

1. **Scores per second, once per source, cached as JSON.** Two low-priority `ffmpeg` passes: *motion* = frame difference at 2 fps on a 96 px grayscale stream (`tblend` + `signalstats`), *audio* = RMS at 8 kHz (`astats`). Both are normalized to the 90th percentile of the source.
2. **Sliding window** (step 2 s) maximizing `0.6 * motion + 0.4 * audio` (motion only if there is no audio). The first and last 20 s are skipped. Segments already used or discarded (1 s margin) are excluded.
3. **Vision check on the top 4 non-overlapping windows.** Three 512 px frames (25/50/75%) in one low-detail call return `{car_visible, high_speed 0..10}`. The best window with a visible car wins, ranked by `0.5 * score + 0.5 * speed/10`. If no window passes or the API fails, the best by score is used. Verdicts are cached per window.
4. **Variants** after a discard use a different length (at least 3 s apart), and never overlap previous segments.

Source selection among several files is also delegated to the model (`hermes_choose`), with a simple fallback.

## Rendering

Landscape sources are center-cropped to 1:1 (`CONTENT_ASPECT`), scaled to 1080 px wide and placed over a blurred copy of the same frame in a 1080x1920 canvas. Vertical sources fill the frame. Scaling is always uniform with `setsar=1`. Black bars baked into the source are detected with `cropdetect` and removed first.

Audio: the chosen song (least used first, random start after `SONG_SKIP_INTRO`, loudness-normalized to -14 LUFS on download) is mixed under/over the game audio (`MUSIC_VOLUME` 0 dB, `GAME_VOLUME` -12 dB), with a fade-in of 0.5 s and a fade-out of 1 s. Encoded with libx264 (`veryfast`, CRF 23), AAC 128k, `+faststart`.

## Quality gate

After each render (`check_output`): exactly 1080x1920, SAR 1:1, duration within 1.5 s, content aspect equal to the crop aspect (1%), and **SSIM >= 0.82** (best of 3 frames) between the output content box and the source frame at the same instant. On failure the file is deleted, the segment is not marked as used and up to `CHECK_RETRIES` alternative windows are tried before a warning goes to the group.

## Telegram approval

```mermaid
sequenceDiagram
    participant N as n8n
    participant H as editing-hermes
    participant T as Telegram group
    participant P as Postiz
    N->>H: /produce, /texts, /notify
    H->>T: sendVideo (width/height/thumbnail) + Approve/Discard
    T->>N: webhook (callback_query)
    N->>H: /telegram/handle
    alt Approve (first click)
        H->>P: POST /posts (YouTube, privacy from env)
        H->>T: edit message "approved by X"
    else Discard (first click)
        H->>T: edit message "discarded by X, preparing variant n/3"
        H-->>H: regenerate (background)
        H->>T: new preview
    end
```

`/lancia` in the group runs the same flow as the 09:00 trigger on demand (one run at a time, guarded by a lock). Buttons and commands are only honoured in the configured group.

## Deployment notes

- Memory limits: editing-hermes 1.5 GB / 1.8 CPU, n8n 1 GB. Media-processing runs with `nice`.
- Dependencies: `requirements.txt` still lists `scenedetect` (not used by the current selection logic) and `deno` (JS runtime helpful for yt-dlp's YouTube extraction).
- Source videos are never deleted by the pipeline.
