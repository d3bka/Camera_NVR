FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PYTHONDONTWRITEBYTECODE=1
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
ARG TARGETARCH=amd64
ARG GO2RTC=1.9.9
ADD --chmod=755 https://github.com/AlexxIT/go2rtc/releases/download/v${GO2RTC}/go2rtc_linux_${TARGETARCH} /usr/local/bin/go2rtc
WORKDIR /srv
COPY requirements.txt .
RUN pip install -r requirements.txt
COPY app ./app
COPY agent ./agent
COPY go2rtc.yaml ./
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
