FROM node:24.21.0-bookworm-slim
RUN mkdir -p /etc/ssl/certs && node -p "require('tls').rootCertificates.join('\\n')" > /etc/ssl/certs/ca-certificates.crt
RUN sed -i 's|http://deb.debian.org|https://deb.debian.org|g' /etc/apt/sources.list.d/debian.sources && \
    apt-get update && apt-get install -y --no-install-recommends bash grep ripgrep sed gawk coreutils findutils diffutils jq python3 bubblewrap && rm -rf /var/lib/apt/lists/*
WORKDIR /opt/worker
COPY package*.json ./
RUN npm ci --ignore-scripts --no-audit --no-fund
COPY --chmod=644 worker.mjs access.py render.ts LICENSE.dsh ./
ENV HOME=/tmp LANG=C.UTF-8
USER 10001:10001
WORKDIR /workspace/observations
ENTRYPOINT ["node","/opt/worker/worker.mjs"]
