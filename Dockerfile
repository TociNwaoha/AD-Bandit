FROM python:3.13-slim
RUN pip install --no-cache-dir --root-user-action=ignore uv==0.14.0
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_NO_CACHE=1 PATH=/app/.venv/bin:$PATH
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --locked --no-dev --no-install-project
COPY alembic.ini ./
COPY migrations migrations
COPY src src
RUN uv sync --locked --no-dev
USER nobody
CMD ["uvicorn", "--factory", "adbandit.local:make_app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
