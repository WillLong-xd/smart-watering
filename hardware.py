"""硬體層：MCP3008 土壤感測器與繼電器水泵，以及不需硬體的模擬版本。"""
import json
import random
import statistics
import threading
import time
from pathlib import Path

import config

CALIBRATION_FILE = Path(__file__).with_name("calibration.json")


class SensorError(Exception):
    """感測器讀值不可信。"""


# ---------------- 校正 ----------------

def load_calibration():
    """回傳 (乾土原始值, 濕土原始值)；尚未校正則回傳 None。"""
    if not CALIBRATION_FILE.exists():
        return None
    data = json.loads(CALIBRATION_FILE.read_text(encoding="utf-8"))
    return data["dry"], data["wet"]


def save_calibration(dry, wet):
    CALIBRATION_FILE.write_text(json.dumps({"dry": dry, "wet": wet}), encoding="utf-8")


def raw_to_percent(raw, dry, wet):
    """把 ADC 原始值換算成 0~100%。乾值比濕值大或小都適用。"""
    percent = (raw - dry) / (wet - dry) * 100
    return round(max(0, min(100, percent)), 1)


# ---------------- 感測器 ----------------

class SoilSensor:
    """透過 SPI 讀取 MCP3008。"""

    def __init__(self):
        import spidev  # 只有樹莓派上才有，所以在這裡才載入
        self._spi = spidev.SpiDev()
        self._spi.open(config.SPI_BUS, config.SPI_DEVICE)
        self._spi.max_speed_hz = 1_000_000
        self._spi.mode = 0

    def _read_once(self):
        # 送出：起始位元、單端模式 + 通道編號、空位元組；回傳 10-bit 結果
        reply = self._spi.xfer2([1, (8 + config.SENSOR_CHANNEL) << 4, 0])
        return ((reply[1] & 0b11) << 8) | reply[2]

    def read_raw(self):
        """取樣多次並回傳中位數；讀值不合理時丟出 SensorError。"""
        samples = []
        for _ in range(config.SAMPLES):
            samples.append(self._read_once())
            time.sleep(0.01)
        return check_samples(samples)

    def close(self):
        self._spi.close()


def check_samples(samples):
    raw = statistics.median(samples)
    if not config.RAW_MIN <= raw <= config.RAW_MAX:
        raise SensorError(f"讀值 {raw} 超出合理範圍，請檢查接線")
    if max(samples) - min(samples) > config.MAX_SPREAD:
        raise SensorError("讀值跳動過大，可能接觸不良")
    return raw


# ---------------- 水泵 ----------------

class Pump:
    """透過繼電器控制水泵。run() 保證時間到、被中止或出錯時都會關閉。"""

    def __init__(self, relay=None):
        if relay is None:
            from gpiozero import OutputDevice
            relay = OutputDevice(config.RELAY_PIN,
                                 active_high=config.RELAY_ACTIVE_HIGH,
                                 initial_value=False)
        self._relay = relay
        self._stop = threading.Event()

    def arm(self):
        """清除上一次的停止訊號，準備澆水。"""
        self._stop.clear()

    def run(self, seconds):
        """抽水指定秒數（不超過上限），回傳實際運作秒數。"""
        seconds = min(seconds, config.MAX_PUMP_SECONDS)
        start = time.monotonic()
        try:
            if not self._stop.is_set():
                self._relay.on()
                self._stop.wait(seconds)
        finally:
            self._relay.off()
        return time.monotonic() - start

    def stop(self):
        """可由其他執行緒呼叫，立即中止抽水。"""
        self._stop.set()

    def close(self):
        self._stop.set()
        self._relay.off()
        self._relay.close()


# ---------------- 模擬 ----------------

class SimulatedSoil:
    """模擬一盆會慢慢變乾的土，同時扮演感測器與繼電器。"""

    DRY, WET = 800, 350

    def __init__(self):
        self._moisture = 45.0
        self._pump_on = False
        self._updated = time.monotonic()
        self._lock = threading.Lock()

    def _update(self):
        now = time.monotonic()
        rate = 7.0 if self._pump_on else -0.7  # 每秒濕度變化（%）
        self._moisture += rate * (now - self._updated)
        self._moisture = max(0.0, min(100.0, self._moisture))
        self._updated = now

    def read_raw(self):
        with self._lock:
            self._update()
            raw = self.DRY + (self.WET - self.DRY) * self._moisture / 100
        return round(raw + random.uniform(-3, 3))

    def on(self):
        with self._lock:
            self._update()
            self._pump_on = True

    def off(self):
        with self._lock:
            self._update()
            self._pump_on = False

    def close(self):
        pass
