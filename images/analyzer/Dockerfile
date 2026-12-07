FROM python:3.12-slim

ARG GITLEAKS_VERSION=8.21.2
ARG TARGETARCH

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/tmp \
    SEMGREP_SEND_METRICS=off \
    SEMGREP_ENABLE_VERSION_CHECK=0 \
    RUFF_CACHE_DIR=/tmp/.ruff_cache \
    NODE_PATH=/usr/local/lib/node_modules

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    nodejs \
    npm \
    && rm -rf /var/lib/apt/lists/*

# Python static analyzers
RUN pip install --no-cache-dir \
    "semgrep>=1.95,<2.0" \
    "bandit>=1.8,<2.0" \
    "ruff>=0.8,<1.0"

# JS/TS static analyzer + security plugin
RUN npm install -g eslint@9 eslint-plugin-security@3 && npm cache clean --force

# Gitleaks binary (detects secrets offline with --no-git)
RUN arch="${TARGETARCH:-amd64}"; \
    if [ "$arch" = "amd64" ]; then gl_arch="x64"; \
    elif [ "$arch" = "arm64" ]; then gl_arch="arm64"; \
    else gl_arch="$arch"; fi; \
    curl -fsSL "https://github.com/gitleaks/gitleaks/releases/download/v${GITLEAKS_VERSION}/gitleaks_${GITLEAKS_VERSION}_linux_${gl_arch}.tar.gz" \
    | tar -xz -C /usr/local/bin gitleaks && \
    chmod 0755 /usr/local/bin/gitleaks

# Pre-download Semgrep Python/JS/TS security rulesets into the image for offline use
RUN mkdir -p /opt/semgrep-rules /opt/eslint /opt/analyzer && \
    curl -fsSL "https://semgrep.dev/c/p/python" -o /opt/semgrep-rules/python.yaml && \
    curl -fsSL "https://semgrep.dev/c/p/javascript" -o /opt/semgrep-rules/javascript.yaml && \
    curl -fsSL "https://semgrep.dev/c/p/typescript" -o /opt/semgrep-rules/typescript.yaml && \
    python3 -c "import yaml, pathlib; rules=[]; [rules.extend((yaml.safe_load(p.read_text()) or {}).get('rules', [])) for p in sorted(pathlib.Path('/opt/semgrep-rules').glob('*.yaml'))]; pathlib.Path('/opt/semgrep-rules/security.yaml').write_text(yaml.safe_dump({'rules': rules}))"

COPY images/analyzer/eslint.config.mjs /opt/eslint/eslint.config.mjs
COPY images/analyzer/run_analyzers.py /opt/analyzer/run_analyzers.py
RUN chmod 0755 /opt/analyzer/run_analyzers.py

# Non-root UID 10001
RUN groupadd --gid 10001 analyzer && \
    useradd --uid 10001 --gid 10001 --create-home --home-dir /home/analyzer analyzer && \
    chmod -R a+rX /opt/semgrep-rules /opt/eslint /opt/analyzer

USER 10001:10001
WORKDIR /workspace

ENTRYPOINT ["python3", "/opt/analyzer/run_analyzers.py"]
