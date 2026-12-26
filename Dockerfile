FROM python:3.12-slim

WORKDIR /app

# Copy only required backend runtime files
COPY "11_التوثيق_والتشغيل/requirements.txt" /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY . /app

ENV PORT=8000
EXPOSE 8000

CMD ["sh", "-c", "uvicorn backend.api.main:app --host 0.0.0.0 --port ${PORT:-8000}"]
