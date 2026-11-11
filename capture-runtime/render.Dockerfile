# Isolated renderer for generated mockup HTML. Build from this directory ONLY (no .env, database or host mounts).
# Same pinned Playwright base as the capture image; on a machine that already has the capture image, build with
#   docker build -f render.Dockerfile --build-arg BASE=outreach-capture:1 -t outreach-render:1 .
# to reuse its layers instead of downloading the base again.
ARG BASE=mcr.microsoft.com/playwright/python:v1.63.0-noble
FROM ${BASE}
USER root
COPY render_worker.py /opt/outreach/render_worker.py
USER pwuser
WORKDIR /tmp
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/tmp
ENTRYPOINT ["python", "-I", "/opt/outreach/render_worker.py"]
