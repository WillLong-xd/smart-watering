"""控制核心：定期量測、判斷是否澆水，並執行所有安全機制。

每盆植物各有一個控制器，各自計算濕度、滲透時間與鎖定狀態。
每個控制器只有一條背景執行緒會操作感測器與水泵；網頁只能「提出要求」，
因此不會發生兩邊同時啟動水泵的情況。
"""
import logging
import threading
import time
from collections import deque
from datetime import datetime

import config
from hardware import SensorError, raw_to_percent

log = logging.getLogger(__name__)


class WateringController:
    def __init__(self, sensor, pump, calibration, clock=time.monotonic, name="植物"):
        self._name = name
        self._sensor = sensor
        self._pump = pump
        self._calibration = calibration  # (dry, wet) 或 None
        self._clock = clock
        self._lock = threading.RLock()
        self._wake = threading.Event()
        self._stopping = False
        self._thread = None

        self._auto = calibration is not None  # 沒校正過就不自動澆水
        self._locked = False
        self._auto_tries = 0
        self._manual_pending = False
        self._pumping = False
        self._raw = None
        self._moisture = None
        self._error = "尚未取得讀值"
        self._good_reads = config.RECOVERY_READS  # 開機後第一次正常讀值即可使用
        self._next_read = 0
        self._last_watered = None
        self._events = deque(maxlen=10)

    # ---------- 給網頁呼叫的方法 ----------

    def request_manual(self):
        """要求手動澆水一次，回傳 (是否接受, 訊息)。"""
        with self._lock:
            if self._pumping or self._manual_pending:
                return False, "水泵正在運作中"
            if self._too_wet():
                return False, f"濕度已達 {config.WET_LIMIT}% 上限，無法澆水"
            wait = self._remaining(config.SOAK_SECONDS)
            if wait > 0:
                return False, f"等待水分滲透，請 {wait} 秒後再澆水"
            self._manual_pending = True
        self._wake.set()
        return True, "已開始手動澆水"

    def set_auto(self, enabled):
        """開關自動澆水；重新開啟時會解除鎖定。"""
        with self._lock:
            if enabled and self._calibration is None:
                return False, "尚未校正感測器，請先執行 calibrate.py"
            self._auto = enabled
            self._locked = False
            self._auto_tries = 0
            self._add_event("開啟自動澆水" if enabled else "關閉自動澆水")
        return True, "自動澆水已" + ("開啟" if enabled else "關閉")

    def emergency_stop(self):
        """立即停止水泵，並關閉自動澆水。"""
        with self._lock:
            self._manual_pending = False
            self._auto = False
            self._pump.stop()
            self._add_event("緊急停止")
        return True, "水泵已停止，自動澆水已關閉"

    def status(self):
        with self._lock:
            return {
                "name": self._name,
                "moisture": self._moisture,
                "raw": self._raw,
                "threshold": config.DRY_THRESHOLD,
                "wet_limit": config.WET_LIMIT,
                "too_wet": self._too_wet(),
                "pumping": self._pumping,
                "auto": self._auto,
                "locked": self._locked,
                "calibrated": self._calibration is not None,
                "error": self._error,
                "soak_remaining": self._remaining(config.SOAK_SECONDS),
                "events": list(self._events),
            }

    # ---------- 背景執行緒 ----------

    def start(self):
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def shutdown(self):
        with self._lock:
            self._stopping = True
            self._pump.stop()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout=5)
        self._pump.close()
        self._sensor.close()

    def _loop(self):
        while not self._stopping:
            try:
                self.step()
            except Exception:  # 任何意外都不能讓控制迴圈停掉
                log.exception("控制迴圈發生錯誤")
                with self._lock:
                    self._error = "控制程式發生錯誤，請查看終端機訊息"
                    self._good_reads = 0
            self._wake.wait(0.5)
            self._wake.clear()

    def step(self):
        """執行一輪：先處理手動要求，再量測並判斷自動澆水。"""
        with self._lock:
            manual = self._manual_pending
        if manual:
            self._water("手動", config.MANUAL_SECONDS)
            return

        if self._clock() < self._next_read:
            return
        self._next_read = self._clock() + config.READ_INTERVAL
        self._measure()
        if self._should_auto_water():
            self._water("自動", config.AUTO_SECONDS)

    # ---------- 內部邏輯 ----------

    def _measure(self):
        try:
            raw = self._sensor.read_raw()
        except (SensorError, OSError) as exc:
            with self._lock:
                if self._good_reads:
                    self._add_event(f"感測器異常：{exc}")
                self._raw = self._moisture = None
                self._error = f"感測器異常：{exc}"
                self._good_reads = 0
            return
        with self._lock:
            self._raw = raw
            if self._calibration:
                self._moisture = raw_to_percent(raw, *self._calibration)
            self._good_reads = min(self._good_reads + 1, config.RECOVERY_READS)
            recovering = self._good_reads < config.RECOVERY_READS
            self._error = "感測器恢復中，確認讀值穩定" if recovering else None

    def _should_auto_water(self):
        with self._lock:
            if self._error or self._moisture is None or self._too_wet():
                return False
            if self._remaining(config.SOAK_SECONDS) > 0:
                return False  # 等水滲透後再判斷
            if self._moisture >= config.DRY_THRESHOLD:
                self._auto_tries = 0
                return False
            if not self._auto or self._locked:
                return False
            if self._auto_tries >= config.MAX_AUTO_TRIES:
                # 可能是水箱沒水、水管脫落，或感測器離開土壤
                self._locked = True
                self._add_event(f"連續澆水 {self._auto_tries} 次仍過乾，已鎖定自動澆水")
                return False
            return True

    def _water(self, kind, seconds):
        with self._lock:
            # 重新確認：等待期間使用者可能剛按下緊急停止
            allowed = self._manual_pending if kind == "手動" else self._auto
            self._manual_pending = False
            if self._stopping or not allowed:
                return
            if kind == "自動":
                self._auto_tries += 1
            self._pump.arm()
            self._pumping = True
        try:
            actual = self._pump.run(seconds)
            with self._lock:
                self._add_event(f"{kind}澆水 {actual:.1f} 秒")
        finally:
            with self._lock:
                self._pumping = False
                self._last_watered = self._clock()

    def _too_wet(self):
        return self._moisture is not None and self._moisture >= config.WET_LIMIT

    def _remaining(self, duration):
        """距離上次澆水滿 duration 秒還剩幾秒。"""
        if self._last_watered is None:
            return 0
        return max(0, round(duration - (self._clock() - self._last_watered)))

    def _add_event(self, text):
        log.info("[%s] %s", self._name, text)
        self._events.appendleft({"time": datetime.now().strftime("%H:%M:%S"), "text": text})
