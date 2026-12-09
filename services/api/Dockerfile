FROM python:3.13-slim

WORKDIR /app/services/api
ENV PYTHONPATH=/app/packages

COPY packages/backend_core/requirements.txt /app/packages/backend_core/requirements.txt
COPY services/api/requirements.txt ./
RUN python -m pip install --no-cache-dir -r requirements.txt

COPY packages/backend_core/ /app/packages/backend_core/
COPY services/api/src/ ./src/

EXPOSE 8000

CMD ["python", "-m", "src.app"]
