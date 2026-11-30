FROM python:3.12-slim

# Install system dependencies (ffmpeg for video processing, nodejs for Prisma CLI engine)
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    tesseract-ocr-eng \
    tesseract-ocr-hin \
    curl \
    nodejs \
    npm \
    && rm -rf /var/lib/apt/lists/*

RUN mkdir -p /opt/instaclip && curl -fsSL --retry 3 \
    https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-tiny-q5_1.bin \
    -o /opt/instaclip/ggml-tiny-q5_1.bin && \
    echo "818710568da3ca15689e31a743197b520007872ff9576237bda97bd1b469c3d7  /opt/instaclip/ggml-tiny-q5_1.bin" | sha256sum -c -
ENV OCR_LANGUAGES=eng+hin

WORKDIR /app

# Copy dependency specifications
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
RUN python -m playwright install --with-deps chromium

# Copy application source
COPY . .

# Generate Prisma Client
RUN DATABASE_URL=postgresql://generate:generate@localhost:5432/generate prisma generate

# Expose port
EXPOSE 8000

ENV PORT=8000
ENV HOST=0.0.0.0

CMD ["python", "run.py"]
