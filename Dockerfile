# syntax=docker/dockerfile:1
FROM python:3.11-slim

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

COPY requirements.txt ./
RUN python -m pip install --no-cache-dir --disable-pip-version-check -r requirements.txt

# Copy the application and tests explicitly. Credentials are runtime inputs,
# never image contents. Do not include a previous calendar working copy.
COPY agent/ ./agent/
COPY run_agent.py pytest.ini ./
COPY demo/ ./demo/
COPY tests/ ./tests/
COPY evaluation/ ./evaluation/
COPY data/calendar.json data/policy.json ./data/
RUN mkdir -p /app/runs /app/evaluation/results

# The CLI owns stdin, approval and logging. agent.core is not a CLI entry point.
ENTRYPOINT ["python", "run_agent.py"]
# Stay interactive by default; --demo and --request remain single-run commands.
CMD []
