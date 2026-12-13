# The task-agent compiler (agent/pipeline/nwagent, Rust) is the same crate the
# edge node runs. Build with: docker build --build-context nwagent=../agent/pipeline/nwagent .
FROM python:3.11-slim AS nwagent
RUN apt-get update && apt-get install -y --no-install-recommends curl build-essential ca-certificates \
    && curl -sSf https://sh.rustup.rs | sh -s -- -y --profile minimal \
    && rm -rf /var/lib/apt/lists/*
ENV PATH=/root/.cargo/bin:$PATH
RUN pip install --no-cache-dir maturin
COPY --from=nwagent . /src
RUN cd /src && maturin build --release -o /wheels

FROM python:3.11-slim

# One dependency list: pyproject.toml + uv.lock (the same set CI tests).
COPY --from=ghcr.io/astral-sh/uv:0.11 /uv /bin/uv

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy PATH=/app/.venv/bin:$PATH PYTHONPATH=/app

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY --from=nwagent /wheels /tmp/wheels
RUN uv pip install --python /app/.venv/bin/python /tmp/wheels/*.whl && rm -rf /tmp/wheels

COPY . .

EXPOSE 8080

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080", "--workers", "1"]
