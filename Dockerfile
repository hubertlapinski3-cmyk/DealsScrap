# Slim image for the 2ememain source. Facebook (M6) will need the Playwright image instead:
#   FROM mcr.microsoft.com/playwright/python:v1.49.0-noble  and  pip install '.[facebook]'
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=Europe/Brussels

RUN apt-get update && apt-get install -y --no-install-recommends tzdata ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 1000 monitor

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install .

COPY config.yaml models.yaml ./
RUN mkdir -p /app/data && chown monitor:monitor /app/data
USER monitor

VOLUME ["/app/data"]
CMD ["python", "-m", "miele_monitor"]
