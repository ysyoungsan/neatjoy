FROM python:3.13-slim

WORKDIR /app/services/worker
ENV PYTHONPATH=/app/packages:/app/services/worker/src

COPY packages/backend_core/requirements.txt /app/packages/backend_core/requirements.txt
COPY services/worker/requirements.txt ./
RUN python -m pip install --no-cache-dir -r requirements.txt

COPY packages/backend_core/ /app/packages/backend_core/
COPY services/worker/src/ ./src/

CMD ["python", "-m", "src.app"]
