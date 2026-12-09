FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    APP_HOST=0.0.0.0 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY pyproject.toml README.md requirements.lock ./
COPY src ./src

# The image's bundled pip keeps builds reproducible; upgrading it here would float with each release.
RUN pip install -c requirements.lock .

RUN useradd --create-home --shell /bin/bash appuser \
    && mkdir -p /data/telegram \
    && chown -R appuser:appuser /app /data/telegram

USER appuser

EXPOSE 4040

ARG GIT_REVISION=unknown
LABEL org.opencontainers.image.revision=$GIT_REVISION

CMD ["telegram-proxy-api"]
