# Untrusted Python sandbox image. No credentials, no package managers usable at runtime
# (read-only rootfs, non-root, no egress). Dependencies are baked in here.
FROM python:3.12.16-slim-trixie@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

RUN apt-get update \
 && apt-get install -y --no-install-recommends git \
 && rm -rf /var/lib/apt/lists/* \
 && pip install --no-cache-dir pytest==9.2.0 \
 && groupadd -g 10001 sandbox \
 && useradd -u 10001 -g 10001 -M -d /workspace -s /usr/sbin/nologin sandbox \
 && mkdir -p /workspace \
 && chown 10001:10001 /workspace \
 && printf 'kubeagent-sandbox-image\n' > /etc/kubeagent-sandbox-release

ENV HOME=/tmp \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    GIT_CONFIG_NOSYSTEM=1

WORKDIR /workspace
USER 10001:10001
# Keep-alive only; all work is driven by the trusted runtime via exec with fixed argv.
CMD ["sleep", "infinity"]
