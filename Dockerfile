FROM python:3.11-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    fonts-dejavu-core \
    v4l-utils \
    libavdevice-dev \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml requirements.txt README.md LICENSE ./
COPY ha_onvif_channel ./ha_onvif_channel

RUN pip install --no-cache-dir -e ".[webrtc]"

EXPOSE 8085 8086 8087

ENTRYPOINT ["ha-onvif-channel"]
CMD ["serve", "--config", "/app/config.yaml"]
