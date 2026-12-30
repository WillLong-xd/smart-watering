"""異常展示：只在模擬模式（--simulate）使用，接真實硬體時不會啟用。

這裡只假造「硬體或網路出了什麼狀況」，偵測、警告、語音提醒與紀錄都由原本的程式處理，
所以展示時看到的反應和真的發生時相同。同一時間只會有一種狀況。
"""
import errno
import io
import json
import logging
import os
import sys
import threading
import time
import urllib.error
import urllib.request

import camera as cam
import config
import plant_id
from hardware import SimulatedSoil, check_samples

log = logging.getLogger(__name__)

# 每一組：(標題, 按下後網頁要打開哪個視窗, [(代號, 按鈕文字, 說明)])
GROUPS = [
    ("感測器", "", [
        ("raw_high", "讀值過高", "感測器讀值變成 1023，超出合理範圍。自動澆水會暫停。"),
        ("raw_low", "讀值過低", "感測器讀值變成 0，超出合理範圍。自動澆水會暫停。"),
        ("loose", "接觸不良", "感測器讀值忽高忽低。自動澆水會暫停。"),
        ("spi", "讀取失敗", "樹莓派無法從 SPI 讀取感測器。自動澆水會暫停。"),
        ("crash", "控制程式錯誤", "控制程式發生沒有預期的錯誤，會停止自動澆水並繼續嘗試。"),
    ]),
    ("澆水", "", [
        ("dry", "土壤過乾", "土壤變得太乾，幾秒內會開始自動澆水。"),
        ("wet", "土壤過濕", "濕度超過上限，自動與手動都不能澆水。"),
        ("no_water", "水箱沒水", "水泵會動，但土壤一直是乾的。連續澆 3 次後鎖定，大約需要 20 秒。"),
    ]),
    ("校正", "", [
        ("uncalibrated", "尚未校正", "清除了校正值，自動澆水停用。"),
        ("cal_read", "校正時讀不到", "已開始校正，但感測器讀值異常，量測會失敗。"),
        ("cal_diff", "乾濕土差太小", "已開始量乾土，約 5 秒後請按「量測濕土」，量完會顯示校正失敗。"),
    ]),
    ("攝影機", "camera", [
        ("cam_missing", "沒插攝影機", "找不到 USB 攝影機。"),
        ("cam_drop", "攝影機中斷", "攝影機用到一半斷線，會自動重新連線。"),
        ("cam_frozen", "沒有畫面", "攝影機有接上，但沒有傳回畫面，等待約 3 秒。"),
        ("cam_ffmpeg", "缺少 ffmpeg", "樹莓派沒有安裝讀取攝影機的 ffmpeg。"),
    ]),
    ("AI 辨識", "identify", [
        ("ai_no_key", "沒有金鑰", "還沒有設定 Gemini 金鑰。"),
        ("ai_bad_key", "金鑰無效", "Gemini 不接受這組金鑰。"),
        ("ai_quota", "額度用完", "Gemini 的免費額度用完了。"),
        ("ai_busy", "Gemini 忙碌", "Gemini 忙碌，重試並換備用模型後仍然失敗。"),
        ("ai_timeout", "Gemini 逾時", "Gemini 太久沒有回應。"),
        ("ai_network", "沒有網路", "樹莓派連不上網際網路。"),
        ("ai_model", "找不到模型", "設定的 Gemini 模型已經不能用。"),
        ("ai_rejected", "要求被拒絕", "Gemini 無法處理這個要求。"),
        ("ai_garbled", "回答看不懂", "Gemini 的回答不符合格式。"),
        ("ai_no_plant", "照片沒有植物", "AI 在照片中找不到植物。"),
        ("ai_unsure", "辨識把握低", "AI 不確定答案，會請使用者仔細核對。"),
    ]),
    ("照料建議", "care", [
        ("care_unknown", "不認識植物", "AI 不認識這個植物名稱。"),
        ("care_no_limits", "沒有可用數字", "AI 給的濕度上下限不合理，改用固定的設定。"),
        ("care_wiki", "連不上維基", "連不上維基百科，由 AI 依一般知識推估。"),
    ]),
    ("系統", "", [
        ("offline", "連不上樹莓派", "網頁連不上澆水系統，約 3 秒後會唸出提醒。"),
        ("storage", "記憶卡已滿", "樹莓派無法寫入檔案。"),
    ]),
]
SHOW = {key: show for _, show, items in GROUPS for key, _, _ in items} | {"storage": "rename"}
TEXT = {key: text for _, _, items in GROUPS for key, _, text in items}

HTTP_CODES = {"ai_bad_key": 403, "ai_quota": 429, "ai_busy": 503, "ai_model": 404, "ai_rejected": 400}
# 只影響其中一項功能的狀況；其他 ai_ 開頭的會影響所有用到 Gemini 的功能
ONLY_IDENTIFY = {"ai_no_plant", "ai_unsure"}
CAMERA_COMMANDS = {  # 取代 ffmpeg 的指令
    "cam_drop": [sys.executable, "-c", ""],                            # 立刻結束
    "cam_frozen": [sys.executable, "-c", "import time; time.sleep(60)"],  # 一直沒有輸出
    "cam_ffmpeg": ["ffmpeg-is-not-installed"],
}


def disk_full(*_):
    raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))


class DemoSoil(SimulatedSoil):
    """可以假裝故障的模擬土壤；讀值和真的感測器一樣要通過 check_samples()。"""

    fault = None
    held = None  # 不是 None 時濕度固定在這個數字，澆水也不會變

    def _update(self):
        super()._update()
        if self.held is not None:
            self._moisture = self.held

    def set_moisture(self, percent, hold=False):
        with self._lock:
            self.held = percent if hold else None
            self._moisture = percent
            self._updated = time.monotonic()

    def read_raw(self):
        return self._check(super().read_raw())

    def read_calibration(self, step):
        return self._check(super().read_calibration("dry" if self.fault == "cal_diff" else step))

    def _check(self, raw):
        if self.fault == "spi":
            raise OSError(errno.EIO, os.strerror(errno.EIO))
        if self.fault == "crash":
            raise RuntimeError("展示用的錯誤")
        samples = [raw] * config.SAMPLES
        if self.fault in ("raw_high", "cal_read"):
            samples = [1023] * config.SAMPLES
        elif self.fault == "raw_low":
            samples = [0] * config.SAMPLES
        elif self.fault == "loose":
            samples = [raw + (config.MAX_SPREAD if i % 2 else -config.MAX_SPREAD) for i in range(config.SAMPLES)]
        return check_samples(samples)


class DemoCamera(cam.SimulatedCamera):
    """有狀況時改用真正的 Camera，只是找到的裝置與指令是假的。"""

    def __init__(self):
        super().__init__()
        self.real = cam.Camera()
        self.fault = None

    def frame(self):
        return self.real.frame() if self.fault else super().frame()

    def close(self):
        self.real.close()


class DemoIdentifier(plant_id.SimulatedIdentifier):
    """有狀況時改用真正的 GeminiIdentifier，只是網路是假的，不會連出去。"""

    def __init__(self):
        super().__init__()
        self.real = plant_id.GeminiIdentifier()
        self.fault = None

    def _broken(self, task):
        fault = self.fault or ""
        if fault in ONLY_IDENTIFY:
            return task == "identify"
        return fault.startswith("ai_") or fault.startswith("care_") and task == "care"

    def identify(self, photo, exclude=()):
        return (self.real if self._broken("identify") else super()).identify(photo, exclude)

    def care(self, name, scientific_name=""):
        return (self.real if self._broken("care") else super()).care(name, scientific_name)

    def answer(self, question, plant, situation):
        return (self.real if self._broken("answer") else super()).answer(question, plant, situation)

    def fake_reply(self, fault):
        """Gemini 有回應時的內容。"""
        if fault == "ai_garbled":
            return "這不是正確的格式"
        if fault in ONLY_IDENTIFY:
            found = fault == "ai_unsure"
            return json.dumps({"found": found, "name": "琴葉榕" if found else "",
                               "scientific_name": "Ficus lyrata" if found else "", "confidence": "low"})
        care = super().care("")
        limits = care.pop("limits")
        usable = fault != "care_no_limits"
        return json.dumps({**care, "known": fault != "care_unknown", "used_reference": False,
                           "low": limits["low"] if usable else 0, "high": limits["high"] if usable else 0,
                           "limits_reason": limits["reason"]})


class Demo:
    def __init__(self, controllers):
        self.controllers = controllers
        self.camera, self.identifier = DemoCamera(), DemoIdentifier()
        self.active = None
        self._pot = 0
        self._lock = threading.Lock()
        self._undo = []       # 恢復正常時要執行的動作
        self._network = None  # 最近一次的網路狀況；恢復後仍保留，還在重試的要求才不會真的連出去
        self._urlopen = urllib.request.urlopen
        urllib.request.urlopen = self._fake_urlopen

    def close(self):
        with self._lock:
            self._clear()
        self.camera.close()
        urllib.request.urlopen = self._urlopen

    def groups(self):
        return [(title, items) for title, _, items in GROUPS]

    def offline(self):
        return self.active == "offline"

    def start(self, key, number):
        """製造一種狀況，回傳 (是否成功, 說明)。"""
        with self._lock:
            self._clear()
            self._pot = number - 1
            controller = self.controllers[self._pot]
            self._forget_fault(controller)
            self.active = key
            ok, message = self._apply(key, controller, controller._sensor)
            if not ok:
                self._clear()
            controller._wake.set()
            return ok, message

    def reset(self):
        with self._lock:
            self._clear()
        return True, "已恢復正常。感測器異常時，要連續 3 次讀值正常才會解除。"

    def _patch(self, target, name, value):
        old = getattr(target, name)
        setattr(target, name, value)
        self._undo.append(lambda: setattr(target, name, old))

    def _clear(self):
        while self._undo:
            self._undo.pop()()
        self.active = self.camera.fault = self.identifier.fault = None
        self.camera.real.close()

    @staticmethod
    def _forget_fault(controller):
        """直接換成另一種狀況時，讓它算成新的一次，才會再次提醒與記錄。"""
        with controller._lock:
            controller._good_reads = config.RECOVERY_READS
            controller._error = None
            controller._next_read = 0

    def _apply(self, key, controller, soil):
        text = TEXT[key]
        if key.startswith("cam_"):
            self._patch(cam, "find_usb_camera", lambda: None if key == "cam_missing" else "demo")
            self._patch(cam, "camera_command", lambda device: CAMERA_COMMANDS[key])
            self._patch(config, "CAMERA_TIMEOUT", 3)
            self.camera.fault = key
        elif key.startswith(("ai_", "care_")):
            self._network = key
            self._patch(plant_id, "load_key", lambda: "" if key == "ai_no_key" else "demo")
            self._patch(config, "GEMINI_RETRY_SECONDS", 1)
            self.identifier.fault = key
        elif key == "storage":
            self._patch(plant_id, "write_private", disk_full)
            self._patch(cam, "save_photo", disk_full)
            self._patch(controller, "_save", disk_full)
        elif key in ("cal_read", "cal_diff"):
            ok, message = controller.start_calibration()
            if not ok:
                return ok, message
            self._undo.append(controller.cancel_calibration)
            self._patch(soil, "fault", key)
            controller.measure_calibration()
        elif key == "uncalibrated":
            self._remove_calibration(controller)
        elif key == "wet":
            soil.set_moisture(95, hold=True)
            self._undo.append(lambda: soil.set_moisture(60))
        elif key in ("dry", "no_water"):
            if controller.status()["calibration"]:
                return False, "感測器校正中，請先完成或取消校正"
            if self._enable_auto(controller):
                text += "（已幫你開啟自動澆水）"
            if key == "dry":
                soil.set_moisture(max(0, controller.status()["threshold"] - 10))
            else:
                self._patch(config, "SOAK_SECONDS", 2)  # 縮短等待，不用等太久才鎖定
                self._undo.append(lambda: self._refill(controller, soil))
                soil.set_moisture(5, hold=True)
        elif key != "offline":
            self._patch(soil, "fault", key)
        return True, text

    @staticmethod
    def _enable_auto(controller):
        status = controller.status()
        if status["auto"] and not status["waiting"] and not status["locked"]:
            return False
        controller.set_auto(True)
        return True

    @staticmethod
    def _refill(controller, soil):
        soil.set_moisture(60)
        if controller.status()["locked"]:
            controller.set_auto(True)

    def _remove_calibration(self, controller):
        with controller._lock:
            old, auto = controller._calibration, controller._auto
            controller._calibration = controller._moisture = None
            controller._auto = False

        def restore():
            with controller._lock:
                if controller._calibration is None:  # 沒有趁展示時重新校正
                    controller._calibration, controller._auto = old, auto
        self._undo.append(restore)

    def _fake_urlopen(self, request, timeout=None):
        """取代真正的網路連線。"""
        fault = self._network
        if "wikipedia.org" in request.host:
            if fault == "care_wiki":
                raise urllib.error.URLError("展示：連不上維基百科")
            return io.BytesIO(json.dumps({"query": {"pages": [{"missing": True}]}}).encode())
        if fault == "ai_timeout":
            time.sleep(2)
            raise TimeoutError("展示：逾時")
        if fault in (None, "ai_network"):
            raise urllib.error.URLError("展示：沒有網路")
        if fault in HTTP_CODES:
            raise urllib.error.HTTPError(request.full_url, HTTP_CODES[fault], "demo", {}, io.BytesIO(b"demo"))
        reply = {"candidates": [{"content": {"parts": [{"text": self.identifier.fake_reply(fault)}]}}]}
        return io.BytesIO(json.dumps(reply).encode())
