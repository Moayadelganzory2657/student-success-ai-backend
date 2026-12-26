FROM python:3.12-slim

WORKDIR /app

# Copy only required backend runtime files
COPY requirements-api.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY . /app

# Arabic fonts for PDF reports (IBM Plex Sans Arabic, OFL) — fetched at build
# time so binary font files stay out of the Git snapshot.
RUN mkdir -p /app/backend/assets/fonts && python - <<'PY'
import urllib.request
base = "https://github.com/google/fonts/raw/main/ofl/ibmplexsansarabic/"
for name in ("IBMPlexSansArabic-Regular.ttf", "IBMPlexSansArabic-Bold.ttf", "OFL.txt"):
    urllib.request.urlretrieve(base + name, "/app/backend/assets/fonts/" + name)
PY

ENV PORT=8000
EXPOSE 8000

CMD ["sh", "-c", "uvicorn backend.api.main:app --host 0.0.0.0 --port ${PORT:-8000}"]
