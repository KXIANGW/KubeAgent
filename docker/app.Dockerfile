# Trusted KubeAgent application image: one image, three roles
# (python -m kubeagent.app api | coordinator | brain). Built by scripts/build_app_image.sh,
# which stages the build context (sources, config, seed project, locked requirements and
# the host's kubectl binary). No credentials are baked in; they come from Secrets.
FROM python:3.12.16-slim-trixie@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

COPY requirements-app.txt /tmp/requirements-app.txt
RUN pip install --no-cache-dir -r /tmp/requirements-app.txt \
 && rm /tmp/requirements-app.txt \
 && groupadd -g 10002 kubeagent \
 && useradd -u 10002 -g 10002 -M -d /app -s /usr/sbin/nologin kubeagent

# Tool channel (PROJECT_SPEC 15.4): the brain runs trusted `kubectl exec` with its
# in-cluster ServiceAccount (pods/exec in the sandbox namespace only).
COPY kubectl /usr/local/bin/kubectl

WORKDIR /app
COPY src /app/src
COPY config /app/config
COPY examples /app/examples

ENV PYTHONPATH=/app/src \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    GRADIO_ANALYTICS_ENABLED=False \
    HOME=/tmp

USER 10002:10002
ENTRYPOINT ["python", "-m", "kubeagent.app"]
