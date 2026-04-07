# ── Hugging Face Spaces – Docker builder requires this at the repo root ──────
# Build context: repo root  (same as: docker build -t sql-debug-env .)
FROM python:3.11-slim

WORKDIR /app

# Copy requirements first (better layer caching)
COPY server/requirements.txt ./server/requirements.txt
RUN pip install --no-cache-dir -r server/requirements.txt

# Copy everything else
COPY . .

# 7860 is the only port HF Spaces will forward
EXPOSE 7860

# Health check so HF knows we're alive
HEALTHCHECK --interval=30s --timeout=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:7860/health')" || exit 1

# Start the server
CMD ["python", "-m", "uvicorn", "server.app:app", "--host", "0.0.0.0", "--port", "7860"]
