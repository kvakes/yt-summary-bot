FROM python:3.12-slim

# deno is the JS runtime yt-dlp needs for YouTube; ffmpeg turns speech into MP3
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg curl unzip ca-certificates \
    && curl -fsSL https://deno.land/install.sh | DENO_INSTALL=/usr/local sh \
    && apt-get purge -y curl unzip && apt-get autoremove -y && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app/ .

# YouTube breaks old yt-dlp versions often, so upgrade it on every start
CMD ["sh", "-c", "pip install --no-cache-dir -q -U 'yt-dlp[default]' || true; exec python -u main.py"]
