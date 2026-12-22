FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg curl git ca-certificates gnupg \
    && rm -rf /var/lib/apt/lists/*

# Node 22: bgutil requires >= 22, and yt-dlp refuses node 20 as a JS runtime
RUN curl -fsSL https://deb.nodesource.com/setup_22.x | bash - \
    && apt-get install -y nodejs \
    && rm -rf /var/lib/apt/lists/*

# Build bgutil-ytdlp-pot-provider
RUN git clone --depth 1 https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git /root/bgutil \
    && cd /root/bgutil/server \
    && npm ci \
    && npx tsc

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && pip install --no-cache-dir -U --pre "yt-dlp[default]" bgutil-ytdlp-pot-provider

COPY . .

EXPOSE 8000

# No background POT server: node + BotGuard ran permanently in a 512 MB instance and the
# container was restarted. The InnerTube path needs no token, and yt-dlp's fallback still
# has the cookies. Node stays installed for yt-dlp's JS challenge solver, which is short-lived.
CMD ["sh", "-c", "exec uvicorn main:app --host 0.0.0.0 --port ${PORT:-8000}"]
