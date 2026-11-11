# Build from this directory ONLY. No .env, database, lead files or host mounts.
FROM mcr.microsoft.com/playwright/python:v1.63.0-noble
RUN python -m pip install --no-cache-dir playwright==1.63.0
COPY worker.py /opt/outreach/worker.py
USER pwuser
WORKDIR /tmp
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/tmp
ENTRYPOINT ["python", "-I", "/opt/outreach/worker.py"]
