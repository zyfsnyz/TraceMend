FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app
COPY backend/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt
COPY backend/app ./app
COPY backend/alembic.ini ./alembic.ini
COPY backend/alembic ./alembic
COPY backend/assets ./assets

RUN groupadd --gid 10001 tracemend \
    && useradd --uid 10001 --gid tracemend --no-create-home --shell /usr/sbin/nologin tracemend \
    && mkdir -p /data \
    && chown -R tracemend:tracemend /app /data
USER tracemend

EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
