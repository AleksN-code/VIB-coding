# Середовище для preflight на ПК: на Windows немає Python і Node — вони тут, у контейнері.
# Ті самі версії, що на Render (Dockerfile.render) і в GitHub Actions (.github/workflows/preflight.yml):
# Python 3.12, Node 22. Docker CLI — щоб зібрати образ Dockerfile.render через Docker Desktop.
#
# Запуск: docker compose run --rm preflight  (див. сервіс preflight у docker-compose.yml)
# Після зміни requirements.txt — перезібрати:
#   docker build -f scripts/preflight.Dockerfile -t vib-coding-preflight:latest .

FROM python:3.12-slim-bookworm

COPY --from=node:22-bookworm-slim /usr/local/bin/node /usr/local/bin/node
COPY --from=node:22-bookworm-slim /usr/local/lib/node_modules /usr/local/lib/node_modules
COPY --from=docker:28-cli /usr/local/bin/docker /usr/local/bin/docker
COPY --from=docker:28-cli /usr/local/libexec/docker/cli-plugins/docker-buildx /usr/local/libexec/docker/cli-plugins/docker-buildx

RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/* \
    && git config --system --add safe.directory /code \
    && git config --system core.autocrlf true

COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt detect-secrets==1.5.0

WORKDIR /code
ENTRYPOINT ["python", "scripts/preflight.py"]
