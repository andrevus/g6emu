# Keystone's Intel image brings Python 3.12, ffmpeg, OpenVINO and Intel's GPU drivers, plus the keystone
# package the detector runs on. Its version must match the detect extra in pyproject.toml (a test checks).
FROM ghcr.io/seearms/keystone:0.1.15-intel
USER root
WORKDIR /
# app/ is this repository's package, copied in by scripts/build-ha-app.sh. Not /app: the base image keeps
# Keystone's own sources there.
COPY app /tmp/g6emu
RUN pip install --no-cache-dir /tmp/g6emu && rm -rf /tmp/g6emu
COPY run.py /run.py
ARG BUILD_VERSION
LABEL io.hass.type="addon" io.hass.arch="amd64" io.hass.version="${BUILD_VERSION}"
ENTRYPOINT ["python3", "-u", "/run.py"]
