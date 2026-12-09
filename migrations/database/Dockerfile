FROM python:3.13-slim

WORKDIR /app

COPY packages/backend_core/requirements.txt ./packages/backend_core/requirements.txt
COPY migrations/database/requirements.txt ./migrations/database/requirements.txt
RUN python -m pip install --no-cache-dir -r migrations/database/requirements.txt

COPY packages/backend_core/ ./packages/backend_core/
COPY migrations/database/ ./migrations/database/

ENTRYPOINT ["alembic", "-c", "migrations/database/alembic.ini"]
CMD ["current"]
