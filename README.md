# Social Autopilot

**An AI-assisted pipeline that turns long gameplay footage into vertical Shorts, with a human approving every post.**

Two clips a day, in English, from source video to YouTube: the system picks the best moments, edits them to 1080x1920 with music, writes the titles, checks its own output, and asks for a go/no-go in a Telegram group before anything is published. It runs on a single small VPS (Hostinger KVM 2) with Docker, no GPU and no queue/broker.

> Status: personal project, running in production for YouTube. Instagram and TikTok are planned (see [Roadmap](#roadmap)).

## Why it's interesting

- **End-to-end AI pipeline, not a notebook.** Ingestion, moment selection, video editing, copywriting, human review and publishing, all automated and wired together with n8n + a FastAPI service.
- **Moment selection with cheap signals first, an LLM last.** Per-second *motion* (frame differences at 2 fps on a 96 px grayscale stream) and *audio loudness* (RMS at 8 kHz) are computed with two low-resolution `ffmpeg` passes and cached. Intro/outro are skipped. Only the top windows get a **vision-LLM check** on 3 small frames ("is a car clearly visible, and how fast does it look?"), so the model is used as a filter, not as the whole algorithm.
- **Human in the loop.** Every clip arrives in a Telegram group with **Approve / Discard** buttons. The first click wins, the message shows who clicked, and **Discard regenerates** a different variant (different segment, different length, different title) up to 3 times per chain.
- **Automatic quality gates.** Each rendered clip is verified before it is ever shown to a human: output size, SAR, duration, aspect-ratio consistency, and an **SSIM comparison** against the source frame at the same timestamp. A clip that fails is deleted and a different window is tried (up to `CHECK_RETRIES`).
- **Simple, light design.** One small Python service (single file), SQLite for state, `ffmpeg` for everything video/audio, `n8n` only as scheduler/webhook glue. No Kafka, no Redis, no vector DB.
- **Copy that avoids repeating itself.** The title generator receives the last 30 titles and the discarded ones, and is told not to reuse them. Structured JSON output (schema-enforced) keeps the texts parseable; a fallback title list keeps the flow alive if the API fails.
- **Cost-aware.** The vision check is one low-detail call with 3 small JPEGs per candidate window (4 windows per clip), cached per window. Measured on real runs: about 620 input + 70 output tokens per window, roughly 2,800 tokens per clip, i.e. about **$0.0004 per clip** at the model's list price (<https://developers.openai.com/api/docs/models>; prices change, re-check before relying on it).

## Architecture

```mermaid
flowchart LR
    T["n8n schedule 09:00<br/>or Telegram /lancia"] --> S["sync-drive<br/>Drive folder + Docs<br/>link-video / link-song"]
    S --> D["yt-dlp<br/>download sources and songs"]
    D --> P["moment selection<br/>motion 2 fps + audio RMS<br/>skip intro/outro"]
    P --> V["vision check<br/>OpenAI: car visible and fast?"]
    V --> R["ffmpeg render<br/>1080x1920, blurred background<br/>1:1 crop, music + loudnorm"]
    R --> Q{"quality gate<br/>size, SAR, aspect, SSIM"}
    Q -- fail --> P
    Q -- pass --> X["OpenAI texts<br/>title, description, hashtags<br/>avoids last 30 titles"]
    X --> G["Telegram group<br/>preview + Approve / Discard"]
    G -- Approve --> PZ["Postiz API"]
    PZ --> YT["YouTube"]
    PZ -.-> IG["Instagram (planned)"]
    PZ -.-> TK["TikTok (planned)"]
    G -- Discard --> RG["regenerate variant<br/>different segment, length, title"]
    RG --> Q
```

### Approve / Discard loop

```mermaid
stateDiagram-v2
    [*] --> pronto: clip rendered and checked
    pronto --> inviato: preview sent to Telegram
    inviato --> approvato: Approve (first click wins)
    inviato --> scartato: Discard (first click wins)
    approvato --> pubblicato: Postiz uploads to YouTube
    scartato --> pronto: regenerate (n < 3)
    scartato --> [*]: cap reached (3 variants)
    pubblicato --> [*]
```

More detail in [docs/architecture.md](docs/architecture.md).

## Stack

| Layer | Tech |
|---|---|
| Orchestration | [n8n](https://n8n.io) (schedule + Telegram webhook), Telegram Bot API |
| Service | Python 3.12, FastAPI, httpx, SQLite (`editing-hermes`) |
| Video / audio | ffmpeg (filters, `signalstats`, `astats`, `ssim`, `loudnorm`), yt-dlp |
| AI | OpenAI Responses API: vision check (low detail) and JSON-schema text generation |
| Sources | Google Drive via rclone and a service account (read-only), Google Docs as link lists |
| Publishing | [Postiz](https://postiz.com) (self-hosted) behind Caddy (automatic HTTPS) |
| Infra | Docker Compose on a Hostinger KVM 2 VPS (Ubuntu 24.04) |

## Repository layout

```
.
├── README.md
├── LICENSE                         MIT
├── .env.example                    variable names and fake values only
├── docker-compose.example.yml      editing-hermes + n8n
├── editing-hermes/
│   ├── app.py                      the whole service (FastAPI endpoints, pipeline, Telegram logic)
│   ├── Dockerfile
│   ├── requirements.txt
│   └── rclone.conf.example         read-only Drive remote (key is mounted, not stored)
├── n8n/workflows/                  exported workflows (no credentials)
│   ├── autopilot-1-produzione.json   09:00 daily flow
│   └── autopilot-2-telegram.json     Telegram webhook -> /telegram/handle
├── infra/
│   ├── bootstrap/setup-base.sh     VPS hardening/bootstrap (Italian comments)
│   └── postiz/                     Postiz + Caddy stack, env generator (Italian comments)
├── scripts/                        verifica-youtube.sh / verifica-gdrive.sh (secret-safe checks)
├── docs/
│   ├── architecture.md
│   ├── runbook.md                  maintenance and troubleshooting
│   ├── Guida-Social-Autopilot.pdf  day-to-day user guide (Italian, 7 pages, with diagrams)
│   └── link-video-template.txt     format of the link-video / link-song Docs
└── tests/smoke_test.py             end-to-end smoke test run inside the container
```

The service code, the Telegram texts and the guide are in Italian because the only user is Italian-speaking; the videos and their titles/descriptions are generated in English.

## Quick start

Prerequisites: a Linux server with Docker, a domain pointing to it (for HTTPS and the Telegram webhook), an OpenAI API key, a Telegram bot (via @BotFather) added to an approval group, a Google Cloud service account with read access to one Drive folder, and cookies for yt-dlp.

1. **Postiz (publisher).** In `infra/postiz/`: `./genera-env.sh your.domain.com`, `mkdir -p data/elasticsearch && sudo chown -R 1000:0 data/elasticsearch`, `docker compose up -d`. This also creates the shared Docker network `autopilot-edge`. Connect your YouTube channel in the Postiz UI and create a Public API key. For Postiz to serve n8n, use `Caddyfile.with-n8n` as the Caddyfile (replace the hostname).
2. **Configuration.**
   ```bash
   cp .env.example .env && chmod 600 .env          # fill in your values
   cp docker-compose.example.yml docker-compose.yml  # replace <YOUR_DOMAIN>
   cp editing-hermes/rclone.conf.example editing-hermes/rclone.conf
   mkdir -p secrets data/{media,hermes,n8n}
   # put gdrive-sa.json and youtube-cookies.txt in ./secrets (never commit them)
   sudo chown -R 1000:1000 data    # the containers run as uid 1000
   ```
3. **Start.** `docker compose up -d --build`
4. **Workflows.** `docker exec n8n n8n import:workflow --separate --input=/workflows`, then activate both workflows in the n8n UI.
5. **Telegram webhook.** `docker exec editing-hermes python -c "import httpx; print(httpx.post('http://localhost:8000/telegram/setup-webhook').json())"`, then send `/chatid` in the group to get `TELEGRAM_CHAT_ID`, put it in `.env` and recreate: `docker compose up -d --force-recreate editing-hermes`.
6. **Smoke test.** `docker exec -i editing-hermes python - < tests/smoke_test.py` (generates a synthetic source, produces one clip, writes texts, never publishes).
7. **First real run.** Keep `PUBLISH_PRIVACY=private`, send `/lancia` in the Telegram group, approve a clip, check the upload, then decide whether to switch to `public`.

Content you provide: videos in the Drive folder, a Google Doc named `link-video` (one YouTube link per line, only creators who consented) and a Doc named `link-song` (one link per line for the background music).

## Configuration

Everything is configured via environment variables, see [.env.example](.env.example). Highlights: `GAME_NAME` and `CHANNEL_HASHTAGS` (the game and hashtags used in prompts and fallback titles), `PUBLISH_PRIVACY` (`private|unlisted|public`, an invalid value stops publishing instead of guessing), `PUBLISH_MODE` (`now|schedule`), `SSIM_MIN`, `CHECK_RETRIES`, `REGEN_MAX`, `CAR_CHECK`, clip durations, music/game volume.

Security notes: secrets live only in `.env` and mounted files (permissions 600), the service exposes no public port (only reachable from n8n on the Docker network), Telegram callbacks are accepted only from the configured group and validated with a webhook secret, and `/health` reports whether secrets are set, never their values.

## Known limits

- Single-user, single-channel, one worker; the daily flow holds a lock so only one run happens at a time.
- Sources are 16:9 gameplay; vertical sources are handled but less tested.
- yt-dlp needs fresh browser cookies from time to time; downloads stop when YouTube rejects them.
- YouTube OAuth app is in Google's *testing* mode: refresh tokens expire after 7 days and, until the app passes the YouTube API audit, uploads may be restricted to private. See <https://developers.google.com/identity/protocols/oauth2#expiration> and <https://developers.google.com/youtube/v3/guides/uploading_a_video>.
- Background music carries a Content ID risk (claims, muted or blocked videos).
- No automated unit tests beyond a smoke test; the SSIM and moment-selection logic were validated by hand on real clips.
- No performance numbers are published here on purpose: there is no analytics collection in the project yet.

## Roadmap

- Instagram Reels via the Instagram Graph API (Meta app, Business/Creator account). <https://developers.facebook.com/docs/instagram-platform/content-publishing>
- TikTok via the Content Posting API (needs an approved app and, for URL uploads, a verified domain). <https://developers.tiktok.com/doc/content-posting-api-get-started>
- YouTube API Services audit, to lift upload restrictions and stop the 7-day token expiry. Form: <https://support.google.com/youtube/contact/yt_api_form>
- Split `app.py` into modules and add unit tests for the scoring and gate logic.
- Collect per-video analytics to close the loop (which moments and titles perform).

## Lessons learned

- **SSIM false positives come from misaligned frames.** The first quality gate compared frames extracted separately from the output and the source, so on fast scenes they were a few frames apart and SSIM dropped (a good clip scored 0.86 against a 0.88 threshold). Fix: extract *one* frame per side at the *exact same instant* (input seek), compare at 3 points and take the best, threshold 0.82. Good clips now score about 0.94-0.97 and deliberately distorted copies about 0.61-0.70 in my tests. A failed clip now triggers a retry on another window instead of being lost.
- **Telegram showed "square, squashed" previews.** The file was correct: `sendVideo` was called without `width`/`height`, so Telegram guessed the box. The service now sends ffprobe dimensions, `supports_streaming` and a thumbnail, then reads back the dimensions Telegram reports and deletes the message if they differ.
- **"Squashed" clips were really letterboxed.** A 16:9 source placed whole into 9:16 becomes a thin strip between huge blurred bands. The layout now center-crops landscape sources to 1:1 over a blurred background, and never stretches (uniform scale + `setsar=1`, enforced by the gate).
- **yt-dlp cookies rotate.** A cookie file stops working after a while; the pipeline treats an auth error as "stop the batch" rather than hammering YouTube, and the runbook documents the refresh.
- **OAuth in testing mode expires every 7 days.** Easy to miss because everything works for a week; it is now a documented weekly check and a roadmap item (audit).
- **Reliable beats clever.** Moment selection is deterministic and cached, the LLM verdicts are cached per window, and every external call has a fallback or a clear error in the Telegram group.

## Copyright and platform terms

This project is a tool; what you feed it is your responsibility. Only use footage you own or that creators explicitly allowed you to use, respect each platform's Terms of Service and API policies (YouTube, Instagram, TikTok, Telegram, Google Drive), and check the license of any music you add. Automated posting must go through the official APIs, as this project does, and the human approval step is there on purpose. Game footage and music can be subject to publisher and label rights. Nothing here is legal advice.

## License

[MIT](LICENSE) © 2026 Luca Besso
