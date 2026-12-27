FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY . /app

# Arabic fonts for PDF reports (هوية مُنجِز: Tajawal للعناوين وCairo للنصوص،
# OFL) — fetched at build time like Sanad so binaries stay out of Git.
# IBM Plex Sans Arabic ships in app/assets/fonts as the in-code fallback;
# a failed optional download never breaks the build or report rendering.
RUN mkdir -p /app/app/assets/fonts && python - <<'PY'
import urllib.request

fonts_dir = "/app/app/assets/fonts/"
optional = {
    "IBMPlexSansArabic-Regular.ttf":
        "https://github.com/google/fonts/raw/main/ofl/ibmplexsansarabic/IBMPlexSansArabic-Regular.ttf",
    "IBMPlexSansArabic-Bold.ttf":
        "https://github.com/google/fonts/raw/main/ofl/ibmplexsansarabic/IBMPlexSansArabic-Bold.ttf",
    "Tajawal-Regular.ttf":
        "https://github.com/google/fonts/raw/main/ofl/tajawal/Tajawal-Regular.ttf",
    "Tajawal-Bold.ttf":
        "https://github.com/google/fonts/raw/main/ofl/tajawal/Tajawal-Bold.ttf",
    "Tajawal-OFL.txt":
        "https://github.com/google/fonts/raw/main/ofl/tajawal/OFL.txt",
    # Cairo ships as a variable font in google/fonts; saved under a stable
    # name. pdf_reports registers it defensively and falls back if needed.
    "Cairo-Variable.ttf":
        "https://github.com/google/fonts/raw/main/ofl/cairo/Cairo%5Bslnt%2Cwght%5D.ttf",
    "Cairo-OFL.txt":
        "https://github.com/google/fonts/raw/main/ofl/cairo/OFL.txt",
}
for name, url in optional.items():
    try:
        urllib.request.urlretrieve(url, fonts_dir + name)
    except Exception as exc:  # optional brand fonts: Plex fallback covers us
        print(f"optional font skipped: {name} ({exc})")
PY

ENV PORT=8000
EXPOSE 8000

CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}"]
