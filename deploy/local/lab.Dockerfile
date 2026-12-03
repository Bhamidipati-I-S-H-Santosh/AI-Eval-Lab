# The example system (RAG pipeline, agent, MCP tools, demo app, demo HR bot).
# Used by deploy/local/docker-compose.yml for the hr-bot, mcp-tools and app services.
# The evalkit platform itself is built from the repository's main Dockerfile.
FROM python:3.12-slim
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUTF8=1 PYTHONPATH=/app HF_HOME=/app/.cache/huggingface
WORKDIR /app
COPY requirements.txt pyproject.toml ./
# CPU-only PyTorch for sentence-transformers (the default wheel pulls in CUDA, ~3 GB more)
RUN pip install torch --index-url https://download.pytorch.org/whl/cpu \
 && pip install -r requirements.txt "pydantic>=2.5" "cryptography>=42" "pandas>=2.0" \
 && groupadd --system --gid 10001 lab \
 && useradd --system --uid 10001 --gid lab --home-dir /app --shell /usr/sbin/nologin lab
COPY evalkit ./evalkit
COPY src ./src
COPY data ./data
COPY examples ./examples
COPY app.py mcp_server.py ./
RUN mkdir -p results .cache && chown -R lab:lab results .cache
USER 10001:10001
EXPOSE 8501 8766 8000
CMD ["streamlit", "run", "app.py", "--server.address", "0.0.0.0", "--server.port", "8501", "--server.headless", "true"]
