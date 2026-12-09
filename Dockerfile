FROM debian:trixie-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=7860 \
    HOST=0.0.0.0

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    fonts-dejavu-core \
    fonts-liberation \
    gir1.2-pango-1.0 \
    poppler-utils \
    python3 \
    python3-bs4 \
    python3-cairo \
    python3-gi \
    python3-gi-cairo \
    python3-lxml \
    python3-pil \
    python3-requests \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY . /app

EXPOSE 7860

CMD ["python3", "app.py"]
