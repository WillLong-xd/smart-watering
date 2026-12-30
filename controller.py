"""控制核心：定期量測、判斷是否澆水，並執行所有安全機制。

每盆植物各有一個控制器，各自計算濕度、滲透時間與鎖定狀態。
每個控制器只有一條背景執行緒會操作感測器與水泵；網頁只能「提出要求」，
因此不會發生兩邊同時啟動水泵的情況。
"""
import logging
import statistics
import threading
import time
from collections import deque
from datetime import datetime

import config
from hardware import SensorError, raw_to_percent

log = logging.getLogger(__name__)


class WateringController:
    def __init__(self, sensor, pump, calibration, clock=time.monotonic, name="植物",
                 save=None, waiting=False, skip_setup=None,
                 limits=None):
        self._name = name
        self._sensor = sensor
        self._pump = pump
        self._calibration = calibration  # (dry, wet) 或 None
        self._save = save  # 儲存校正值的函式 save(dry, wet)；模擬模式不儲存
        self._cal = None   # 網頁校正的進度；不是 None 就代表校正中，期間一律不澆水
        self._clock = clock
        self._lock = threading.RLock()
        self._wake = threading.Event()
        self._stopping = False
        self._thread = None

        self._limits = limits or config.MOISTURE_PROFILES["normal"]  # (低於多少澆水, 到多少不再澆)
        self._waiting = waiting        # 初次設定未完成：不自動澆水，手動澆水不受影響
        self._skip_setup = skip_setup  # 記住使用者略過設定的函式，重新啟動後才不會又要等
        self._auto = calibration is not None  # 沒校正過就不自動澆水
        self._locked = False
        self._auto_tries = 0
        self._manual_pending = False
        self._pumping = False
        self._pump_kind = None  # 這次抽水是「自動」還是「手動」
        self._raw = None
        self._moisture = None
        self._error = "尚未取得讀值"
        self._good_reads = config.RECOVERY_READS  # 開機後第一次正常讀值即可使用
        self._next_read = 0
        self._last_watered = None
        self._events = deque(maxlen=config.MAX_EVENTS)

    # ---------- 給網頁呼叫的方法 ----------

    def request_manual(self):
        """要求手動澆水一次，回傳 (是否接受, 訊息)。"""
        with self._lock:
            if self._cal:
                return False, "感測器校正中，暫時無法澆水"
            if self._pumping or self._manual_pending:
                return False, "水泵正在運作中"
            if self._too_wet():
                return False, f"濕度已達 {self._limits[1]}% 上限，無法澆水"
            if self._remaining(config.SOAK_SECONDS) > 0:
                return False, "等待水分滲透中，暫時無法澆水"
            self._manual_pending = True
        self._wake.set()
        return True, "已開始手動澆水"

    def set_auto(self, enabled):
        """開關自動澆水；重新開啟時會解除鎖定，設定未完成時則視為略過設定。"""
        with self._lock:
            if self._cal:
                return False, "感測器校正中，請先完成或取消校正"
            if enabled and self._calibration is None:
                return False, "尚未校正感測器，請先按「校正感測器」"
            if enabled and self._waiting:
                try:
                    if self._skip_setup:
                        self._skip_setup()
                except OSError as exc:
                    log.exception("無法記住略過設定")
                    return False, f"無法儲存設定：{exc}"
                self._waiting = False
                self._add_event("略過植物設定")
            if self._locked:
                self._add_event("解除自動澆水鎖定")
            self._change_auto(enabled)
            self._locked = False
            self._auto_tries = 0
        return True, "自動澆水已" + ("開啟" if enabled else "關閉")

    def _change_auto(self, enabled):
        """設定和原本不同時才記錄。"""
        if enabled != self._auto:
            self._auto = enabled
            self._add_event("自動澆水由「關閉」改為「開啟」" if enabled else "自動澆水由「開啟」改為「關閉」")

    def rename(self, name):
        with self._lock:
            self._name = name

    def record(self, text):
        """把網頁上的設定變更記到最近紀錄。"""
        with self._lock:
            self._add_event(text)

    def set_limits(self, limits):
        """更換濕度下限與上限，立即生效。"""
        with self._lock:
            if tuple(limits) != self._limits:
                old, self._limits = self._limits, tuple(limits)
                self._auto_tries = 0
                self._add_event(f"澆水設定由「低於 {old[0]}% 澆水、{old[1]}% 停止」"
                                f"改為「低於 {limits[0]}% 澆水、{limits[1]}% 停止」")

    def finish_setup(self):
        """使用者按下「完成設定」後呼叫；自動澆水若是開啟的，從此刻才開始運作。"""
        with self._lock:
            if self._waiting:
                self._waiting = False
                self._add_event("植物設定完成")

    def emergency_stop(self):
        """立即停止水泵，並關閉自動澆水。"""
        with self._lock:
            self._manual_pending = False
            if self._cal:
                self._cal["enable_auto"] = False
            self._pump.stop()
            self._add_event("緊急停止")
            self._change_auto(False)
        return True, "水泵已停止，自動澆水已關閉"

    # 校正流程：開始 → 量乾土 → 量濕土（成功就儲存）→ 感測器插回植物後按完成。
    # 最後一步不能省：感測器還在移動時讀值會偏乾，太早恢復會誤觸發自動澆水。

    def start_calibration(self):
        with self._lock:
            if self._cal:
                return False, "已經在校正中"
            if self._pumping or self._manual_pending:
                return False, "水泵正在運作中，請稍後再校正"
            self._cal = {
                "step": "dry", "dry": None, "measuring": False, "values": [], "error": None,
                "enable_auto": self._calibration is None,  # 第一次校正完成後開啟自動澆水
            }
            self._add_event("開始校正，暫停澆水")
        return True, "開始校正，期間不會澆水"

    def measure_calibration(self):
        """要求量測目前步驟的土；實際讀取由背景執行緒進行。"""
        with self._lock:
            if not self._cal or self._cal["step"] == "done":
                return False, "目前沒有需要量測的步驟"
            if self._cal["measuring"]:
                return False, "正在量測中"
            self._cal.update(measuring=True, values=[], error=None)
        self._wake.set()
        return True, "量測中，請勿移動感測器"

    def finish_calibration(self):
        with self._lock:
            if not self._cal or self._cal["step"] != "done":
                return False, "校正尚未完成"
            if self._cal["enable_auto"]:
                self._change_auto(True)
            self._end_calibration()
            if self._auto and self._waiting:
                return True, "校正完成，植物設定完成後就會開始自動澆水"
            state = "開啟" if self._auto else "關閉"
        return True, f"校正完成，自動澆水目前為{state}"

    def cancel_calibration(self):
        with self._lock:
            if not self._cal or self._cal["step"] == "done":
                return False, "目前沒有可取消的校正"
            self._end_calibration()
            self._add_event("取消校正")
        return True, "已取消校正，校正值沒有變更"

    def status(self):
        with self._lock:
            return {
                "name": self._name,
                "moisture": self._moisture,
                "raw": self._raw,
                "threshold": self._limits[0],
                "wet_limit": self._limits[1],
                "too_wet": self._too_wet(),
                "pumping": self._pumping,
                "auto_pumping": self._pumping and self._pump_kind == "自動",
                "auto": self._auto,
                "locked": self._locked,
                "waiting": self._waiting,
                "calibrated": self._calibration is not None,
                "calibration": self._cal and {
                    "step": self._cal["step"],
                    "measuring": self._cal["measuring"],
                    "count": len(self._cal["values"]),
                    "total": config.CALIBRATION_READS,
                    "error": self._cal["error"],
                },
                "error": self._error,
                "fault": self._good_reads < config.RECOVERY_READS,  # 異常後到恢復穩定前都算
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
                    if self._good_reads == config.RECOVERY_READS:
                        self._add_event("控制程式發生錯誤，請查看終端機訊息", error=True)
                    self._error = "控制程式發生錯誤，請查看終端機訊息"
                    self._good_reads = 0
            self._wake.wait(0.5)
            self._wake.clear()

    def step(self):
        """執行一輪：先處理手動要求，再量測並判斷自動澆水。"""
        with self._lock:
            manual = self._manual_pending
            measuring = self._cal is not None and self._cal["measuring"]
        if measuring:
            self._calibration_read()
            return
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
                if self._good_reads == config.RECOVERY_READS:  # 還沒恢復穩定前又異常，算同一次
                    self._add_event(f"感測器異常：{exc}", error=True)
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

    def _calibration_read(self):
        """校正時每輪讀一次，讀滿次數後取中位數。"""
        with self._lock:
            cal = self._cal
            if not cal:
                return
        try:
            raw, error = self._sensor.read_calibration(cal["step"]), None
        except (SensorError, OSError) as exc:
            raw, error = None, f"量測失敗：{exc}"
        with self._lock:
            if self._cal is not cal:
                return  # 讀取期間使用者取消了校正
            if error:
                cal.update(measuring=False, values=[], error=error)
                self._add_event(f"校正{error}", error=True)
                return
            self._raw = raw
            cal["values"].append(raw)
            if len(cal["values"]) < config.CALIBRATION_READS:
                return
            value = statistics.median(cal["values"])
            cal.update(measuring=False, values=[])
            if cal["step"] == "dry":
                cal.update(step="wet", dry=value)
            else:
                self._apply_calibration(cal, value)

    def _apply_calibration(self, cal, wet):
        dry = cal["dry"]
        if dry - wet < config.CALIBRATION_MIN_DIFF:
            cal["error"] = (f"乾土（{dry:g}）應該明顯大於濕土（{wet:g}）。"
                            "請確認感測器在濕土中再量一次，或取消後重新開始。")
            self._add_event(f"校正失敗：乾土 {dry:g}、濕土 {wet:g} 差距太小", error=True)
            return
        try:
            if self._save:
                self._save(dry, wet)
        except (OSError, ValueError) as exc:
            log.exception("無法儲存校正值")
            cal["error"] = f"無法儲存校正值：{exc}"
            self._add_event(cal["error"], error=True)
            return
        old, self._calibration = self._calibration, (dry, wet)
        cal["step"] = "done"
        new = f"乾 {dry:g}、濕 {wet:g}"
        if old is None:
            self._add_event(f"校正成功，設定為「{new}」")
        elif tuple(old) == (dry, wet):
            self._add_event("校正成功，數值和原本相同")
        else:
            self._add_event(f"校正成功，由「乾 {old[0]:g}、濕 {old[1]:g}」改為「{new}」")

    def _end_calibration(self):
        """離開校正模式；清掉舊濕度並立刻重新量測。"""
        self._cal = None
        self._moisture = None
        self._locked = False
        self._auto_tries = 0
        self._next_read = 0
        self._wake.set()

    def _should_auto_water(self):
        with self._lock:
            if self._cal:
                return False
            if self._error or self._moisture is None or self._too_wet():
                return False
            if self._remaining(config.SOAK_SECONDS) > 0:
                return False  # 等水滲透後再判斷
            if self._moisture >= self._limits[0]:
                self._auto_tries = 0
                return False
            if not self._auto or self._locked or self._waiting:
                return False
            if self._auto_tries >= config.MAX_AUTO_TRIES:
                # 可能是水箱沒水、水管脫落，或感測器離開土壤
                self._locked = True
                self._add_event(f"連續澆水 {self._auto_tries} 次仍過乾，已鎖定自動澆水", error=True)
                return False
            return True

    def _water(self, kind, seconds):
        with self._lock:
            # 重新確認：等待期間使用者可能剛按下緊急停止
            allowed = self._manual_pending if kind == "手動" else self._auto
            self._manual_pending = False
            if self._stopping or self._cal or not allowed:
                return
            if kind == "自動":
                self._auto_tries += 1
            self._pump.arm()
            self._pumping = True
            self._pump_kind = kind
        try:
            actual = self._pump.run(seconds)
            with self._lock:
                self._add_event(f"{kind}澆水 {actual:.1f} 秒")
        finally:
            with self._lock:
                self._pumping = False
                self._last_watered = self._clock()

    def _too_wet(self):
        return self._moisture is not None and self._moisture >= self._limits[1]

    def _remaining(self, duration):
        """距離上次澆水滿 duration 秒還剩幾秒。"""
        if self._last_watered is None:
            return 0
        return max(0, round(duration - (self._clock() - self._last_watered)))

    def _add_event(self, text, error=False):
        """error 代表異常，網頁會用紅色字顯示。"""
        log.info("[%s] %s", self._name, text)
        self._events.appendleft({"time": datetime.now().strftime("%H:%M:%S"), "text": text, "error": error})
