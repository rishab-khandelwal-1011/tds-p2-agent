FROM python:3.13-slim

WORKDIR /app

# Install standard CLI utilities commonly needed by TDS tasks (git, sqlite3, curl, jq, unzip, file).
RUN apt-get update && apt-get install -y --no-install-recommends \
    git \
    sqlite3 \
    curl \
    jq \
    unzip \
    file \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir uv

COPY pyproject.toml README.md ./
RUN uv sync --no-dev --no-install-project

COPY src ./src
COPY AGENTS.md ./
RUN uv sync --no-dev

CMD ["uv", "run", "tds-agent"]
