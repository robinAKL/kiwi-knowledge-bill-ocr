FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATA_DIR=/data \
    HOST=:: \
    PORT=8080

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Only what the server runs: no tests, fixtures, scratch output or infra.
COPY assessor/ assessor/
COPY pipeline/__init__.py pipeline/build_merchant_memory.py pipeline/
COPY schemas/ schemas/
COPY docs/classification-guide.md docs/
COPY web/ web/

RUN useradd --create-home --uid 10001 app && mkdir -p /data && chown app /data
USER app

EXPOSE 8080
CMD ["python", "assessor/server.py"]
