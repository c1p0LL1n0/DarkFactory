# Exposure stage-2 service. Python standard library only: nothing to install at
# build time and nothing to fetch at run time, which the service has none of.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PORT=8080 \
    STATE_DIR=/data

WORKDIR /app
COPY exposure/ /app/exposure/

RUN mkdir -p /data

EXPOSE 8080

CMD ["python", "-m", "exposure"]