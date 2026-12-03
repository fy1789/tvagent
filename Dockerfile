FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    HOME=/data \
    TZ=Asia/Shanghai \
    TVAGENT_ADB_BIN=/opt/platform-tools/adb

WORKDIR /app

# aapt reads application labels out of pulled APKs; there is no adb-only way to
# resolve a label from a resource id. openssh-client is for delegating repair to
# the host's tv_connect.sh. tzdata ensures TZ controls local time in schedules and logs.
RUN apt-get update \
    && apt-get install -y --no-install-recommends aapt openssh-client tzdata \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

# The adb binary is bind-mounted from the host at /opt/platform-tools so this
# container uses exactly the build the host watchdog already trusts. Downloading
# platform-tools inside the image would be fragile here: dl.google.com is not
# reliably reachable from this network.
RUN useradd -r -u 10001 tvagent \
    && mkdir -p /data \
    && chown -R tvagent:tvagent /data /app

USER tvagent

EXPOSE 8666

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8666"]
