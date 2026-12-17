# PrizePicks Edge Finder - Discord bot (Railway / any Docker host)
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Install dependencies first so code changes don't bust the cache.
COPY pyproject.toml ./
COPY src ./src
RUN pip install .

# Config files are read from the working directory (CONFIG_PATH etc. can override).
COPY config.yaml payouts.yaml stat_map.yaml ./

# Run as an unprivileged user.
RUN useradd --create-home --uid 10001 bot && chown -R bot /app
USER bot

CMD ["python", "-m", "edgebot.bot"]
