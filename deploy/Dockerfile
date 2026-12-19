# Container image for the CLOUD service only.
# The edge nodes and the dashboard run on your laptop.
#
#   docker build -f deploy/Dockerfile -t inventory-cloud .
#   docker run -p 8000:8000 inventory-cloud
#
# Then point the edges at it:
#   export CLOUD_URL=http://localhost:8000
#   python -m edge_service.main --store-id S1

FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    CONFIG_PATH=configs/config.yaml \
    PORT=8000

WORKDIR /app

# LightGBM needs libgomp at runtime. Installing dependencies before copying the
# source keeps this layer cached when only the code changes.
RUN apt-get update \
 && apt-get install -y --no-install-recommends libgomp1 curl \
 && rm -rf /var/lib/apt/lists/*

COPY deploy/requirements-cloud.txt .
RUN pip install --no-cache-dir -r requirements-cloud.txt

# Only what the cloud service actually imports.
COPY common/      ./common/
COPY agents/      ./agents/
COPY ml_models/   ./ml_models/
COPY cloud_service/ ./cloud_service/
COPY simulation/  ./simulation/
COPY configs/     ./configs/
COPY alembic.ini  ./alembic.ini
COPY alembic/     ./alembic/

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD curl -sf http://localhost:${PORT}/health || exit 1

CMD ["sh", "-c", "uvicorn cloud_service.main:app --host 0.0.0.0 --port ${PORT}"]
