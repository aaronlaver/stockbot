FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN useradd --create-home --uid 1000 stockbot
WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install . && mkdir -p /app/exports && chown stockbot:stockbot /app/exports

USER stockbot
CMD ["stockbot", "--help"]
