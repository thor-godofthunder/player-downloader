# Multi-Platform Downloader Bot

Download bot for **YouTube / Shorts / Instagram Reels, Posts, Stories / 1500+ other sites** — no official APIs. Uses `yt-dlp`, `gallery-dl`, `instaloader`. Delivers via a local Telegram Bot API server (2GB uploads). Proxy pool: sticky per job, rotate on failure. Full admin panel from inline buttons.

## What you get

- **Downloads** — YouTube video/Shorts, audio-only mp3, Instagram Reels / posts / carousels / Stories (Stories need an Instagram session), generic 1500+ sites.
- **Admin panel** — everything configurable from buttons: concurrency, cooldown, default quality, daily quota, feature on/off, proxy management + live test, cookies upload, Instagram session, queue kill, broadcast, maintenance mode.
- **Proxy pool** — ~100 residential proxies, sticky per job, auto-marked bad on failure, re-enable from panel.
- **Robust** — per-user daily quota, unlimited users list, ban/unban, per-job cancel button, live progress bar, conflict suppression, graceful shutdown.

## Requirements

| Component | Why | Install |
|---|---|---|
| Python 3.10+ | runtime | your host |
| **ffmpeg** | audio extraction + remux | `apt install ffmpeg` / `brew install ffmpeg` |
| **local Bot API server** | >50MB uploads (2GB) | [build or docker](#local-bot-api-server) |
| deno *(optional)* | yt-dlp JS signature solving | `curl -fsSL https://deno.land/install.sh \| sh` |
| bgutil PO token provider *(optional)* | beats YouTube bot-check | [docker run](#po-token-provider) |

## Files
