FROM python:3.12-slim

# ffmpeg + fpcalc (Chromaprint) за отпечатъците, речници за кирилица/английски, часови зони
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg libchromaprint-tools tzdata wbulgarian wamerican \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

ENV MUSIC_DIR=/music \
    DATA_DIR=/data \
    PORT=8095 \
    PUID=1000 \
    PGID=1000 \
    TZ=UTC \
    PYTHONUNBUFFERED=1

EXPOSE 8095
ENTRYPOINT ["/entrypoint.sh"]
