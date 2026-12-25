FROM python:3.13-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HOME=/home/inventory \
    LOG_DIR=/app/instance/logs \
    KKM_DATA_DIR=/app/instance/kkm/data \
    KKM_LOG_DIR=/app/instance/kkm/logs \
    KKM_POLLER_ENABLED=false \
    IMAGEIO_FFMPEG_EXE=/usr/bin/ffmpeg

# PDF generation (Pango/Harfbuzz/fonts), media metadata/playback, and the
# existing unprivileged TCP and ICMP network tools used by inventory.
RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates fonts-dejavu-core fontconfig \
        libpango-1.0-0 libpangoft2-1.0-0 libharfbuzz0b libharfbuzz-subset0 \
        libffi8 libjpeg62-turbo libopenjp2-7 \
        ffmpeg iproute2 iputils-ping nmap openssh-client \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt requirements-constraints.txt ./
RUN pip install --no-cache-dir -r requirements.txt && pip check \
    && python -c "from weasyprint import HTML; assert HTML(string='<p>PDF fixture</p>').write_pdf().startswith(b'%PDF')" \
    && ffprobe -version >/dev/null

# Explicit runtime source only. The ignore rules also keep uploads, nested
# dotenv files, private registry caches, keys and logs out of the build context.
COPY app.py config.py models.py logger.py excel_utils.py migrate_database.py migrate_password_vault.py script_utils.py wtware_client.py wtware_ssh.py ./
COPY static/ ./static/
COPY templates/ ./templates/
COPY ./migrations/ ./migrations/
COPY scripts/device_signal.py ./scripts/device_signal.py

RUN groupadd -g 10001 inventory \
    && useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin inventory \
    && mkdir -p /app/instance /app/static/uploads /app/backup-status \
    && chown -R inventory:inventory /app/instance /app/static/uploads /home/inventory \
    && chmod 700 /app/instance

USER 10001:10001
EXPOSE 8000
HEALTHCHECK --interval=10s --timeout=5s --start-period=60s --retries=6 \
    CMD python -c "from urllib.request import build_opener, ProxyHandler; assert build_opener(ProxyHandler({})).open('http://127.0.0.1:8000/healthz', timeout=3).status == 200"

# One threaded worker preserves the application's existing Socket.IO and
# in-process watchdog/background state. Access logs omit query strings.
CMD ["gunicorn", "--bind", "0.0.0.0:8000", "--worker-class", "gthread", "--workers", "1", "--threads", "32", "--timeout", "120", "--access-logfile", "-", "--access-logformat", "%(h)s %(m)s %(U)s %(s)s %(L)s", "app:app"]
