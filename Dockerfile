FROM python:3.13-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    libpq-dev gcc && \
    rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

RUN mkdir -p /app/logs

# The entrypoint waits for the shared database and the pettycashv3 schema that
# Flask (Module 1) owns, then runs Django's migrations. `sed` strips CRLF so the
# script still runs when the repo is checked out on Windows with autocrlf.
COPY docker/entrypoint.sh /usr/local/bin/entrypoint.sh
RUN sed -i 's/\r$//' /usr/local/bin/entrypoint.sh && \
    chmod +x /usr/local/bin/entrypoint.sh

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

EXPOSE 8020

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
# Shell form so the host-injected PORT is honoured; exec keeps gunicorn as the signal target.
# --timeout 120 (the user, 2026-12-11; the same as petty-cash-api): an upload compresses a photo
# and sends it to B2 (minty_shared.storage: three tries within 51 s). The default 30 s killed a
# worker mid-upload on 2026-12-10 and a payment request was left submitted without its file.
CMD exec gunicorn -w 4 --timeout 120 -b "0.0.0.0:${PORT:-8020}" config.wsgi:application
