#!/bin/sh
# Refuse to start without the API key: the proxy adds it server-side; the browser never holds it.
if [ -z "${RAILMIND_API_KEY:-}" ]; then
  echo "05-require-api-key: RAILMIND_API_KEY is not set; refusing to start" >&2
  exit 1
fi
