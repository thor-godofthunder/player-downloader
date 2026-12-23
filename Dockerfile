# ─── Base image ───
FROM python:3.10-slim

# ─── Env ───
ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    DEBIAN_FRONTEND=noninteractive

# ─── System deps ───
# ffmpeg  → yt-dlp audio extraction + remux
# curl    → used by deno install + healthchecks
# ca-certificates → HTTPS to Telegram / proxy / yt-dlp
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      ffmpeg \
      ca-certificates \
      curl \
 && rm -rf /var/lib/apt/lists/*

# ─── Optional: deno (helps yt-dlp solve YouTube JS signatures) ───
RUN curl -fsSL https://deno.land/install.sh | DENO_INSTALL=/usr/local sh
ENV PATH="/usr/local/bin:${PATH}"

# ─── Workdir ───
WORKDIR /app

# ─── Python deps (layer cached separately) ───
COPY requirements.txt .
RUN pip install --upgrade pip \
 && pip install -r requirements.txt

# ─── App files ───
COPY main.py .
COPY proxies.txt .
# .env should NOT be baked in — pass via env_file / secrets
# but if you want it inside the image for a self-contained deploy:
# COPY .env .

# ─── State dirs (mount as volumes in compose for persistence) ───
RUN mkdir -p downloads

# ─── Run ───
CMD ["python", "main.py"]
