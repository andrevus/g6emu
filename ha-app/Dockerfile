FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg git && rm -rf /var/lib/apt/lists/*
# app/ is this repository's package, copied in by scripts/build-ha-app.sh.
COPY app /app
RUN pip install --no-cache-dir "/app[detect]" && rm -rf /app
COPY run.py /run.py
ARG BUILD_VERSION
LABEL io.hass.type="addon" io.hass.arch="amd64" io.hass.version="${BUILD_VERSION}"
ENTRYPOINT ["python3", "-u", "/run.py"]
