FROM python:3.13-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

RUN groupadd --system edge2 && useradd --system --gid edge2 --home-dir /app edge2

COPY requirements.txt constraints-schema-034.txt ./
RUN pip install --no-cache-dir -r requirements.txt -c constraints-schema-034.txt

COPY app ./app
COPY migrations ./migrations
COPY scripts ./scripts
COPY tests/fixtures/stdev_cat_recovered.json ./tests/fixtures/
RUN chmod +x scripts/*.sh scripts/*.py && chown -R edge2:edge2 /app

USER edge2
EXPOSE 8790

HEALTHCHECK --interval=15s --timeout=5s --start-period=20s --retries=5 \
  CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8790/health', timeout=4)"

CMD ["./scripts/start.sh"]

FROM base AS test
USER root
RUN apt-get update \
    && apt-get install -y --no-install-recommends nodejs \
    && rm -rf /var/lib/apt/lists/*
COPY requirements-dev.txt .
RUN pip install --no-cache-dir -r requirements-dev.txt
COPY tests ./tests
COPY pine ./pine
COPY docker-compose.yml .env.example ./
COPY infra ./infra
COPY ops ./ops
RUN chown -R edge2:edge2 /app
USER edge2
CMD ["sh", "-c", "node tests/test_operator_time.js && node tests/test_heatmap_state.js && node tests/test_monitor_presentation.js && node tests/test_diagnostics_navigation.js && node tests/test_notifications.js && node tests/test_workspace_derivations.js && node tests/test_activation_feasibility.js && node tests/test_mrz_robustness.js && node tests/test_mrz_robustness_report.js && python3 -m unittest discover -s tests -v"]
