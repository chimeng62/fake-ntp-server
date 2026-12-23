FROM python:3.12-slim

LABEL org.opencontainers.image.title="fake-ntp-server" \
      org.opencontainers.image.description="Lightweight zero-dependency fake NTP server with configurable UTC offset and read-only status Web UI" \
      org.opencontainers.image.source="https://github.com/chimeng62/fake-ntp-server"

RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*

ENV PYTHONUNBUFFERED=1 \
    PORT=123 \
    OFFSET=-3600 \
    WEB_PORT=8085 \
    LOG_BUFFER_SIZE=200

WORKDIR /app

COPY fakentp.py /app/fakentp.py

EXPOSE 123/udp 8085/tcp

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
    CMD ["python", "/app/fakentp.py", "--healthcheck"]

CMD ["python", "/app/fakentp.py"]
