# RailMind API image. Source runs from /app (PYTHONPATH) so PROJECT_ROOT resolves to /app and
# db/migrations and scripts/eval (mock LLM policy) are found. Dependencies are the exact pins from
# pyproject.toml. No secrets are baked in: DATABASE_URL and RAILMIND_API_KEY come from compose.
FROM python:3.12-slim@sha256:46cb7cc2877e60fbd5e21a9ae6115c30ace7a077b9f8772da879e4590c18c2e3

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1 PYTHONPATH=/app/src
WORKDIR /app

COPY pyproject.toml /app/pyproject.toml
RUN python -c "import tomllib;print('\n'.join(tomllib.load(open('pyproject.toml','rb'))['project']['dependencies']))" \
        > /tmp/requirements.txt \
    && pip install --no-cache-dir -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt

COPY src /app/src
COPY db /app/db
COPY scripts/eval /app/scripts/eval

RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin railmind \
    && mkdir -p /app/logs /app/data/metrics/store/api \
    && chown -R 10001:10001 /app/logs /app/data
USER 10001

EXPOSE 8000
CMD ["python", "-m", "railmind.api"]
