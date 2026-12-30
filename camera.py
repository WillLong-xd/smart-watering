"""攝影機：提供即時畫面並儲存植物照片，使用 USB 網路攝影機（Logitech C270）。

由 ffmpeg 讀取攝影機並輸出連續的 JPEG，這裡只負責取出最新的一張。
沒有人在看畫面時會自動關閉攝影機。
"""
import glob
import itertools
import logging
import os
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import config

log = logging.getLogger(__name__)

PHOTO_DIR = Path(__file__).with_name("photos")
SAMPLE_DIR = Path(__file__).with_name("sim_camera")
JPEG_START, JPEG_END = b"\xff\xd8", b"\xff\xd9"


class CameraError(Exception):
    """攝影機無法使用；訊息會直接顯示在網頁上。"""


# ---------------- 照片 ----------------

def photo_path(channel):
    """照片跟著感測器通道走，和校正值一樣，植物改名後仍找得到。"""
    return PHOTO_DIR / f"CH{channel}.jpg"


def skip_path(channel):
    return PHOTO_DIR / f"CH{channel}.skipped"


def skip_setup(channel):
    """記住使用者選擇略過拍照與辨識。"""
    PHOTO_DIR.mkdir(exist_ok=True)
    skip_path(channel).touch()


def is_jpeg(data):
    return data.startswith(JPEG_START) and JPEG_END in data[-64:]


def save_photo(channel, data):
    """先寫到暫存檔再取代，途中斷電也不會弄壞原本的照片。"""
    PHOTO_DIR.mkdir(exist_ok=True)
    path = photo_path(channel)
    temporary = path.with_suffix(".tmp")
    temporary.write_bytes(data)
    os.replace(temporary, path)


# ---------------- 尋找攝影機 ----------------

def find_usb_camera():
    """樹莓派有許多不是攝影機的 /dev/video*，所以只找 USB 裝置。"""
    devices = sorted(glob.glob("/dev/v4l/by-id/usb-*-video-index0"))
    return devices[0] if devices else None


def camera_command(device):
    # 讀取攝影機的 MJPEG 格式才有足夠的幀數；重新編碼可確保每張都是瀏覽器能開的完整 JPEG
    return ["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "v4l2", "-input_format", "mjpeg",
            "-framerate", str(config.CAMERA_FPS),  # 只拿需要的張數，減少 USB 傳輸量
            "-video_size", f"{config.CAMERA_WIDTH}x{config.CAMERA_HEIGHT}", "-i", device,
            "-vf", f"fps={config.CAMERA_FPS}", "-q:v", "4", "-f", "mjpeg", "-"]


# ---------------- 攝影機 ----------------

class Camera:
    def __init__(self):
        self._changed = threading.Condition()
        self._process = None
        self._frame = None
        self._frame_time = 0
        self._last_request = 0

    def available(self):
        return find_usb_camera() is not None

    def frame(self):
        """回傳最新畫面（JPEG）；攝影機尚未開啟時會先開啟。"""
        with self._changed:
            self._last_request = time.monotonic()
            if self._process is None:
                self._start()
            process = self._process
            self._changed.wait_for(
                lambda: self._frame or self._process is not process, config.CAMERA_TIMEOUT)
            if self._process is not process:
                raise CameraError("攝影機中斷了，正在重新連線。一直沒有畫面時，請重新插拔 USB")
            stalled = time.monotonic() - self._frame_time > config.CAMERA_TIMEOUT
            if not self._frame or stalled:
                self._stop()
                raise CameraError("攝影機沒有傳回畫面，請檢查接線")
            return self._frame

    def close(self):
        with self._changed:
            self._stop()

    # 以下 _start、_stop 都必須在持有 self._changed 時呼叫

    def _start(self):
        device = find_usb_camera()
        if device is None:
            raise CameraError("找不到攝影機，請確認 USB 已插好")
        errors = tempfile.TemporaryFile()
        try:
            process = subprocess.Popen(camera_command(device), stdin=subprocess.DEVNULL,
                                       stdout=subprocess.PIPE, stderr=errors)
        except OSError as exc:
            errors.close()
            raise CameraError(
                "缺少 ffmpeg，請在樹莓派執行 sudo apt install -y ffmpeg") from exc
        self._process = process
        threading.Thread(target=self._read, args=(process, errors), daemon=True).start()
        threading.Thread(target=self._close_when_idle, args=(process,), daemon=True).start()

    def _stop(self):
        process, self._process, self._frame = self._process, None, None
        self._changed.notify_all()
        if process:
            process.kill()  # 沒有檔案要收尾，直接結束最快；系統會自動釋放攝影機
            process.wait()

    def _read(self, process, errors):
        """從連續的輸出中切出一張張 JPEG，只保留最新的。"""
        buffer = b""
        with process.stdout, errors:
            while chunk := process.stdout.read1(65536):
                buffer += chunk
                while (end := buffer.find(JPEG_END)) >= 0:
                    start = buffer.find(JPEG_START, 0, end)
                    if start >= 0:
                        self._publish(process, buffer[start:end + 2])
                    buffer = buffer[end + 2:]
            with self._changed:
                if self._process is process:  # 不是我們主動關閉的
                    errors.seek(0)
                    # C270 每張畫面都會出現 APP fields 的警告，不影響使用，所以略過
                    lines = [line for line in errors.read().decode(errors="replace").splitlines()
                             if "APP fields" not in line and "message repeated" not in line]
                    log.warning("攝影機程式結束：%s", "\n".join(lines)[-500:])
                    self._stop()

    def _publish(self, process, frame):
        with self._changed:
            if self._process is process:
                self._frame, self._frame_time = frame, time.monotonic()
                self._changed.notify_all()

    def _close_when_idle(self, process):
        while True:
            time.sleep(1)
            with self._changed:
                if self._process is not process:
                    return
                if time.monotonic() - self._last_request > config.CAMERA_IDLE_SECONDS:
                    self._stop()
                    return


class SimulatedCamera:
    """模擬模式：輪流播放幾張畫好的植物圖。"""

    def __init__(self):
        frames = [p.read_bytes() for p in sorted(SAMPLE_DIR.glob("*.jpg"))]
        self._frames = itertools.cycle(frames)

    def available(self):
        return True

    def frame(self):
        return next(self._frames)

    def close(self):
        pass
