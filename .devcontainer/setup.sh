#!/bin/bash
set -e

echo "=== 1. ติดตั้ง arduino-cli ==="
curl -fsSL https://raw.githubusercontent.com/arduino/arduino-cli/master/install.sh | sudo BINDIR=/usr/local/bin sh

echo "=== 2. เพิ่มบอร์ด ESP32 (ขั้นตอนนี้อาจใช้เวลา 2-4 นาที) ==="
arduino-cli config init --overwrite
arduino-cli config add board_manager.additional_urls https://espressif.github.io/arduino-esp32/package_esp32_index.json
arduino-cli core update-index
arduino-cli core install esp32:esp32

echo "=== 3. ติดตั้งไลบรารีพื้นฐานของ ESP32 ==="
arduino-cli lib install "ArduinoJson"
arduino-cli lib install "WebSockets"
arduino-cli lib install "WiFiManager"

echo "=== 4. ติดตั้งไลบรารี Python สำหรับ Compile Server ==="
pip install --no-cache-dir aiohttp pyserial

echo "=== 5. ติดตั้ง cloudflared สำหรับเปิด Tunnel ==="
curl -L https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64 -o /tmp/cloudflared
sudo install -m 755 /tmp/cloudflared /usr/local/bin/cloudflared
rm -f /tmp/cloudflared

echo "=== ติดตั้งเสร็จสมบูรณ์! ==="
