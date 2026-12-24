#!/usr/bin/env bash
# 樹莓派安裝腳本：安裝所需套件並開啟 SPI。用法：bash install.sh
set -e
sudo apt-get update
sudo apt-get install -y python3-flask python3-gpiozero python3-lgpio python3-spidev
sudo raspi-config nonint do_spi 0   # 0 代表「開啟」

echo
echo "安裝完成。請重新開機（sudo reboot），接著依序執行："
echo "  python3 calibrate.py   # 校正感測器"
echo "  python3 app.py         # 啟動系統"
