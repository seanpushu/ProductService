FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
# Simulated checkout workflows run as a one-off ECS task from this image (docs/ORDERS.md).
COPY scripts/simulate_checkouts.py ./scripts/simulate_checkouts.py
# Load-test catalog seeding (run as a one-off task; refuses databases not ending in _loadtest).
COPY scripts/loadtest_seed.py ./scripts/loadtest_seed.py
COPY scripts/loadtest_app.py scripts/loadtest_dbstats.py ./scripts/
COPY loadtest/loadgen.py ./loadtest/loadgen.py

# Commit SHA exposed by GET /version. The version number itself lives only in app/config.py.
ARG GIT_SHA=local
ENV GIT_SHA=${GIT_SHA} \
    PYTHONUNBUFFERED=1

# Run as an unprivileged user.
RUN useradd --create-home --uid 10001 appuser
USER appuser

EXPOSE 8080

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080"]
