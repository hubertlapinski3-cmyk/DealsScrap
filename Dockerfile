# Slim image for the 2ememain monitor and the add-on server.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=Europe/Brussels \
    HF_HOME=/app/data/models \
    FASTEMBED_CACHE_PATH=/app/data/models

RUN apt-get update && apt-get install -y --no-install-recommends tzdata ca-certificates libgl1 libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 1000 monitor

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install '.[photos]'

COPY config.yaml models.yaml prices.csv ./
RUN mkdir -p /app/data && chown monitor:monitor /app/data
USER monitor

VOLUME ["/app/data"]
CMD ["python", "-m", "miele_monitor"]
