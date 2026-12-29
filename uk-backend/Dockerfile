FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY server.py .

RUN mkdir -p /app/cache

ENV VOT_UK_HOST=0.0.0.0 \
    VOT_UK_PORT=8787 \
    PYTHONUNBUFFERED=1

EXPOSE 8787

CMD ["python", "server.py"]
