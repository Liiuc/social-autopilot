# Runbook

Day-to-day operation and maintenance. Paths assume the docker-compose layout from the README (`docker compose` run in the repo folder on the server).

## Daily operation

- 09:00 (Europe/Rome) n8n starts the flow and two clips arrive in the Telegram group.
- `/lancia` in the group starts the same flow on demand. If a run is already in progress, the bot says so.
- **Approve**: uploads through Postiz right away (`PUBLISH_MODE=now`) with the privacy in `PUBLISH_PRIVACY`.
- **Discard**: prepares a new variant (different segment, length and title), up to `REGEN_MAX` (3) per chain, then stops until the next run.
- Add material by dropping videos in the Drive folder, or links (one per line) in the Doc `link-video`; add songs as links in the Doc `link-song`. Lines starting with `#` and empty lines are ignored. See `docs/link-video-template.txt`.

## Weekly / periodic checks

| Task | When | How |
|---|---|---|
| Renew the YouTube OAuth token | every 7 days while the Google project is in *testing* mode | Postiz UI > reconnect the YouTube channel. Goes away after the OAuth app is verified/published. |
| Refresh yt-dlp cookies | when downloads fail with an auth error ("sign in to confirm", "use --cookies") | Export a fresh Netscape-format cookie file, replace `secrets/youtube-cookies.txt`, then run `scripts/verifica-youtube.sh` (checks format without printing content). Use a secondary account. |
| Back up secrets | after any change | Back up `.env` (includes `N8N_ENCRYPTION_KEY`) and the Postiz `.env` (`ENCRYPTION_KEY`) outside the server. Losing them means reconnecting channels and re-creating n8n credentials. |
| Postiz DB backup | before upgrades | `docker compose exec -T postiz-postgres pg_dump -U postiz-user postiz-db-local \| gzip > backups/postiz-$(date +%F).sql.gz` (in `infra/postiz`) |
| Updates | when needed | Pin the Postiz version in its `.env` (`POSTIZ_VERSION`), back up, then `docker compose pull && docker compose up -d`. |

## Common commands

```bash
# after changing .env
docker compose up -d --force-recreate editing-hermes

# logs
docker logs --tail 100 editing-hermes
docker logs --tail 100 n8n

# health (shows which secrets are set, never their values)
docker exec editing-hermes python -c "import httpx;print(httpx.get('http://localhost:8000/health').json())"

# list recent videos and their status
docker exec editing-hermes python -c "import httpx;print(httpx.get('http://localhost:8000/videos?limit=10').json())"

# smoke test (synthetic source, no publishing)
docker exec -i editing-hermes python - < tests/smoke_test.py
```

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| No clips at 09:00 | n8n workflow inactive, or no new material | Activate "Autopilot 1" in n8n; add videos/links. The bot posts a warning when there is nothing new. |
| "inviate 1 clip su 2" | One clip failed the quality gate or a download failed | Read the error in the message; the service already retries other windows (`CHECK_RETRIES`). Try `/lancia` again. |
| Quality gate error (SSIM, aspect, size) | Distorted or misaligned render | Check `docker logs editing-hermes` for the `controllo proporzioni FALLITO` line; thresholds are `SSIM_MIN`, `CHECK_RETRIES`. |
| Downloads stop with an auth message | yt-dlp cookies expired | Refresh cookies (see above). The batch stops on purpose to avoid hammering YouTube. |
| Approve shows "Errore nella programmazione" | Invalid `PUBLISH_PRIVACY` / `PUBLISH_MODE`, Postiz down, expired channel token | Fix the value, check `docker logs postiz`, reconnect the channel. Nothing is posted in the error case. |
| Video uploaded but private | Google project not verified (API Services audit) | Expected until the audit passes; see README roadmap. |
| Buttons do nothing | Webhook not registered or wrong secret | Re-run `/telegram/setup-webhook`; check `TELEGRAM_WEBHOOK_SECRET` and `TELEGRAM_WEBHOOK_URL`. |
| Drive sync empty | Folder not shared with the service account, wrong `GDRIVE_FOLDER_ID` | Share the folder (viewer) with the service account email; run `scripts/verifica-gdrive.sh`. |
| Postiz can't reach itself from a container | Hairpin NAT through the public IP | Always use the internal URL `http://postiz:5000/api/public/v1`, never the public hostname. |
| Elasticsearch restarts (Postiz stack) | Wrong ownership | `sudo chown -R 1000:0 data/elasticsearch` |
| Caddy has no certificate | DNS or ports 80/443 | Check `docker compose logs caddy`; Let's Encrypt allows few certificates per week, use staging for tests and don't delete `data/caddy-data`. |

## Security checklist

- `.env`, `secrets/`, cookies and the Drive service-account key are in `.gitignore`; check `git status` before every commit.
- Never paste tokens or cookies in chat or issues; mount them as files with 600/640 permissions.
- Rotate the Telegram bot token and the Postiz API key if they leak, then recreate the service.
- Keep `PUBLISH_PRIVACY=private` while testing.
