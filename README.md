# 智慧植物自動澆水系統

Raspberry Pi 5 + MCP3008 + 土壤濕度感測器 + MOS 模組（HW-517）水泵 + Flask 網頁。

| 檔案 | 用途 | 對應分工 |
|---|---|---|
| `config.py` | 腳位、門檻、秒數等所有設定 | 共用 |
| `hardware.py` | SPI 讀取感測器、GPIO 控制水泵、模擬硬體 | 感測器與馬達 |
| `calibrate.py` | 乾土／濕土校正 | 感測器與馬達 |
| `controller.py` | 自動澆水判斷與安全機制 | Python 控制 |
| `app.py`、`templates/index.html` | 主程式、API、手機網頁 | Flask 網頁 |
| `install.sh` | 樹莓派安裝套件、開啟 SPI | 共用 |
| `tests/test_system.py` | 自動測試（不需硬體） | 共用 |

## 1. 在電腦上模擬（不需硬體）

```
python -m pip install -r requirements.txt
python app.py --simulate
```

開啟 http://localhost:5000 。模擬模式縮短了等待時間，約 15 秒後就會看到第一次自動澆水。

執行測試：`python -m unittest discover tests`

## 2. 接線

**接線前請先關閉樹莓派電源。**

MCP3008（缺口朝上，左上角為第 1 腳）：

| MCP3008 腳位 | 接到 |
|---|---|
| 16 VDD、15 VREF | 3.3V（實體腳位 1） |
| 14 AGND、9 DGND | GND（實體腳位 6） |
| 13 CLK | GPIO11（實體腳位 23） |
| 12 DOUT | GPIO9 / MISO（實體腳位 21） |
| 11 DIN | GPIO10 / MOSI（實體腳位 19） |
| 10 CS | GPIO8 / CE0（實體腳位 24） |
| 1 CH0 | 感測器 1 的類比輸出（AO / AOUT） |
| 2 CH1 | 感測器 2 的類比輸出（有接第二組才需要） |

土壤感測器：VCC 接 **3.3V**，GND 接 GND。原始值範圍 0~1023，**數值越大代表越乾**。

水泵由 HW-517 MOS 模組控制，High（3.3V）= 開，Low（0V）= 關：

| HW-517 | 水泵 1 | 水泵 2（選用） |
|---|---|---|
| TRIG/PWM | GPIO17（實體腳位 11） | GPIO27（實體腳位 13） |
| 訊號 GND | GND（實體腳位 14） | GND（實體腳位 20） |
| VIN+ / VIN− | 獨立 5V 變壓器的正極／負極 | 同左 |
| OUT+ / OUT− | 水泵正極／負極 | 水泵正極／負極 |

### 啟用第二組

程式預設只使用第一組。第二組感測器與水泵都接好後，打開 `config.py`，把 `POTS` 裡「植物 2」那行開頭的 `#` 刪掉，再執行 `python3 calibrate.py`。沒接感測器時請不要啟用。

注意事項：

- MCP3008 與感測器都用 3.3V。若 MCP3008 接 5V，DOUT 會輸出 5V 而損壞樹莓派。
- 水泵使用獨立的 5V 變壓器，不可由樹莓派供電。兩組水泵可能同時運作，變壓器電流要足夠。
- 水泵負極要接模組的 OUT−，不可直接接到電源負極，否則水泵會一直運作。
- 直流水泵兩端建議並聯一顆飛輪二極體（如 1N4007，有環的一端接正極）。
- 電路與電源要放在比水箱高、不會被水噴到的位置。

## 3. 樹莓派設定

Raspberry Pi 5 注意事項：

- 作業系統請用 Raspberry Pi OS Bookworm 或更新版本，並先更新到最新。
- 電源建議用官方 27W（5V/5A）USB-C 變壓器。
- 本專案用 `gpiozero` + `lgpio` 控制 GPIO。舊教學常用的 `RPi.GPIO` 不支援 Pi 5，請不要改用它。
- 重新開機後可執行 `ls /dev/spidev0.0`，有顯示這個檔案就代表 SPI 已開啟。

1. 下載程式：

   ```
   sudo apt install -y git
   git clone https://github.com/WillLong-xd/smart-watering.git
   cd smart-watering
   ```

2. 安裝套件並開啟 SPI，完成後重新開機：

   ```
   bash install.sh
   sudo reboot
   ```

3. **第一次測試時先不要接水泵的 5V 電源。** 啟動程式後，模組的指示燈（若有）應該是不亮的，澆水時才亮。
4. 校正（必做，沒校正的那一組不會自動澆水）：`python3 calibrate.py`
5. 啟動：`python3 app.py`
6. 用 `hostname -I` 查 IP，手機連同一個 Wi-Fi，開啟 `http://<樹莓派IP>:5000`。

之後要更新程式，在 `smart-watering` 資料夾執行 `git pull`。

有些學校的 Wi-Fi 會阻擋裝置互連，展示時可改用手機熱點。

## 4. 運作流程與安全機制

每 5 秒量測一次 → 濕度低於 35% → 抽水 3 秒 → 等待滲透 60 秒 → 再判斷。

| 機制 | 行為 |
|---|---|
| 單次抽水上限 | 自動與手動都不會超過 `MAX_PUMP_SECONDS` |
| 滲透等待 | 任何一次澆水後，`SOAK_SECONDS` 內不會自動澆水 |
| 感測器異常 | 讀值超出範圍或跳動過大時停止自動澆水，連續 3 次正常才恢復 |
| 連續澆水鎖定 | 自動澆 3 次仍過乾就鎖定（可能沒水、水管脫落或感測器離開土壤） |
| 手動間隔 | 兩次澆水至少間隔 `MANUAL_COOLDOWN` 秒 |
| 緊急停止 | 立即關閉所有水泵並關閉自動澆水 |

已知限制：

- 感測器異常時仍可手動澆水，請自行確認土壤狀況。
- 斷線的類比輸入可能飄移到看似正常的數值，不一定能偵測到；此時由抽水上限與連續澆水鎖定保護。
- 若程式在抽水途中被強制終止（`kill -9`）或系統當機，軟體無法保證關閉水泵，無人看管時水箱請只放少量的水。
- 網頁沒有登入功能，同一個網路上的人都能操作，請勿開放到網際網路。
