FROM python:3.11

# Install FFmpeg and fonts for image processing
RUN apt-get update && apt-get install -y \
    ffmpeg \
    fonts-dejavu \
    fonts-liberation \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY . /app

RUN pip install --upgrade pip
RUN pip install -r requirements.txt
RUN playwright install --with-deps chromium

COPY . .

CMD ["python", "-m", "FileStream"]
