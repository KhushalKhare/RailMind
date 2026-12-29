# RailMind persistent metrics exporter. Base image pinned by digest (python 3.12-slim).
FROM python:3.12-slim@sha256:46cb7cc2877e60fbd5e21a9ae6115c30ace7a077b9f8772da879e4590c18c2e3
RUN pip install --no-cache-dir prometheus-client==0.21.1
COPY exporter.py /app/exporter.py
USER nobody
ENV RAILMIND_METRICS_STORE=/metrics RAILMIND_EXPORTER_PORT=9464 PYTHONUNBUFFERED=1
EXPOSE 9464
CMD ["python", "/app/exporter.py"]
