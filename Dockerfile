FROM python:3.13-slim

WORKDIR /app

RUN pip install --no-cache-dir uv

COPY pyproject.toml README.md ./
RUN uv sync --no-dev --no-install-project

COPY src ./src
COPY AGENTS.md ./
RUN uv sync --no-dev

CMD ["uv", "run", "tds-agent"]
