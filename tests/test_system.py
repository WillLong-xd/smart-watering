"""不需硬體的測試。在 smart_watering 資料夾執行：python -m unittest discover tests"""
import io
import json
import sys
import tempfile
import threading
import unittest
import time
import urllib.error
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import camera as cam
import config
import demo
from app import create_app, pot_name, setup_options
from controller import WateringController
import hardware
import plant_id
import plant_wiki
import voice
from hardware import Pump, SensorError, SoilSensor, check_samples, raw_to_percent

DRY, WET = 800, 300


class FakeSensor:
    def __init__(self, percent):
        self.percent = percent  # None 代表感測器故障

    def read_raw(self):
        if self.percent is None:
            raise SensorError("測試故障")
        return DRY + (WET - DRY) * self.percent / 100

    def read_calibration(self, step):
        return self.read_raw()

    def close(self):
        pass


class FakePump:
    def __init__(self):
        self.runs = []

    def arm(self): pass
    def stop(self): pass
    def close(self): pass

    def run(self, seconds):
        self.runs.append(seconds)
        return seconds


class FakeOutput:
    def __init__(self):
        self.active = False
        self.was_on = False

    def on(self): self.active = self.was_on = True
    def off(self): self.active = False
    def close(self): pass


class ControllerTest(unittest.TestCase):
    def make(self, percent, calibration=(DRY, WET)):
        self.now = 1000.0
        self.sensor, self.pump = FakeSensor(percent), FakePump()
        self.c = WateringController(self.sensor, self.pump, calibration, lambda: self.now)

    def tick(self, seconds):
        self.now += seconds
        self.c.step()

    def test_dry_soil_waters_then_soaks(self):
        self.make(10)
        self.c.step()
        self.assertEqual(self.pump.runs, [config.AUTO_SECONDS])
        self.tick(config.SOAK_SECONDS - 5)
        self.assertEqual(len(self.pump.runs), 1)
        self.tick(10)
        self.assertEqual(len(self.pump.runs), 2)

    def test_wet_soil_does_not_water(self):
        self.make(config.DRY_THRESHOLD)
        self.c.step()
        self.assertEqual(self.pump.runs, [])

    def test_sensor_fault_blocks_auto_until_stable(self):
        self.make(None)
        self.c.step()
        self.assertIn("異常", self.c.status()["error"])
        self.sensor.percent = 10
        for _ in range(config.RECOVERY_READS - 1):
            self.assertTrue(self.c.status()["fault"])  # 恢復穩定前不算新的異常
            self.tick(config.READ_INTERVAL)
        self.assertEqual(self.pump.runs, [])
        self.tick(config.READ_INTERVAL)
        self.assertEqual(len(self.pump.runs), 1)

    def test_locks_after_repeated_failures_and_unlocks(self):
        self.make(10)
        for _ in range(config.MAX_AUTO_TRIES + 3):
            self.tick(config.SOAK_SECONDS + 1)
        self.assertEqual(len(self.pump.runs), config.MAX_AUTO_TRIES)
        self.assertTrue(self.c.status()["locked"])
        self.c.set_auto(True)
        self.tick(config.READ_INTERVAL)
        self.assertEqual(len(self.pump.runs), config.MAX_AUTO_TRIES + 1)

    def test_manual_watering_waits_for_soak(self):
        self.make(80)
        self.assertTrue(self.c.request_manual()[0])
        self.assertFalse(self.c.request_manual()[0])
        self.c.step()
        self.assertEqual(self.pump.runs, [config.MANUAL_SECONDS])
        self.now += config.SOAK_SECONDS - 5
        self.assertFalse(self.c.request_manual()[0])
        self.now += 5
        self.assertTrue(self.c.request_manual()[0])

    def test_cannot_water_at_or_above_wet_limit(self):
        self.make(config.WET_LIMIT)
        self.c.step()
        ok, message = self.c.request_manual()
        self.assertFalse(ok)
        self.assertIn("上限", message)
        self.tick(config.READ_INTERVAL)
        self.assertEqual(self.pump.runs, [])
        self.sensor.percent = config.WET_LIMIT - 1  # 變乾後恢復可用
        self.tick(config.READ_INTERVAL)
        self.assertTrue(self.c.request_manual()[0])

    def test_emergency_stop_cancels_everything(self):
        self.make(10)
        self.c.request_manual()
        self.c.emergency_stop()
        self.c.step()
        self.assertEqual(self.pump.runs, [])
        self.assertFalse(self.c.status()["auto"])

    def test_uncalibrated_never_auto_waters(self):
        self.make(10, calibration=None)
        self.c.step()
        self.assertEqual(self.pump.runs, [])
        self.assertFalse(self.c.set_auto(True)[0])


class CalibrationTest(unittest.TestCase):
    """網頁校正流程。預設感測器在乾土（0%），自動澆水開啟。"""

    def make(self, calibration=(DRY, WET), save=None):
        self.now = 1000.0
        self.saved = []
        self.sensor, self.pump = FakeSensor(0), FakePump()
        self.c = WateringController(self.sensor, self.pump, calibration, lambda: self.now,
                                    save=save or (lambda *v: self.saved.append(v)))

    def measure(self, percent):
        self.sensor.percent = percent
        self.assertTrue(self.c.measure_calibration()[0])
        for _ in range(config.CALIBRATION_READS):
            self.c.step()
        return self.c.status()["calibration"]

    def idle(self):
        for _ in range(5):
            self.now += config.SOAK_SECONDS + 1
            self.c.step()

    def test_full_flow_never_waters_until_finished(self):
        self.make()
        self.assertTrue(self.c.start_calibration()[0])
        self.idle()
        self.assertFalse(self.c.request_manual()[0])
        self.assertFalse(self.c.set_auto(True)[0])
        self.assertEqual(self.measure(10)["step"], "wet")
        self.assertEqual(self.measure(90)["step"], "done")
        self.assertEqual(self.saved, [(750, 350)])
        self.sensor.percent = 0  # 感測器移動途中看起來很乾
        self.idle()
        self.assertEqual(self.pump.runs, [])
        self.assertTrue(self.c.finish_calibration()[0])
        self.assertIsNone(self.c.status()["calibration"])
        self.c.step()
        self.assertEqual(self.pump.runs, [config.AUTO_SECONDS])

    def test_auto_setting_after_calibration(self):
        """第一次校正會開啟自動澆水；原本關閉或按過緊急停止則維持關閉。"""
        for name, calibration, action, expected in (
                ("first", None, None, True),
                ("was off", (DRY, WET), lambda: self.c.set_auto(False), False),
                ("stopped", None, "stop", False)):
            with self.subTest(name):
                self.make(calibration)
                if callable(action):
                    action()
                self.c.start_calibration()
                if action == "stop":
                    self.c.emergency_stop()
                self.measure(0)
                self.measure(100)
                self.c.finish_calibration()
                self.assertEqual(self.c.status()["auto"], expected)

    def test_wrong_order_is_rejected(self):
        self.make()
        self.c.start_calibration()
        self.measure(90)
        state = self.measure(10)
        self.assertEqual(state["step"], "wet")
        self.assertIn("明顯大於", state["error"])
        self.assertFalse(self.c.finish_calibration()[0])
        self.assertTrue(self.c.cancel_calibration()[0])
        self.assertEqual(self.saved, [])
        self.assertEqual(self.c._calibration, (DRY, WET))

    def test_sensor_fault_can_be_retried(self):
        self.make()
        self.c.start_calibration()
        state = self.measure(None)
        self.assertEqual((state["step"], state["measuring"]), ("dry", False))
        self.assertIn("測試故障", state["error"])
        self.assertEqual(self.measure(0)["step"], "wet")

    def test_save_failure_keeps_old_calibration(self):
        def fail(*_):
            raise OSError("磁碟已滿")
        self.make(save=fail)
        self.c.start_calibration()
        self.measure(10)
        with self.assertLogs("controller", "ERROR"):
            state = self.measure(90)
        self.assertEqual(state["step"], "wet")
        self.assertEqual(self.c._calibration, (DRY, WET))

    def test_cannot_start_while_watering_is_pending(self):
        self.make()
        self.c.request_manual()
        self.assertFalse(self.c.start_calibration()[0])


class FirstUseTest(unittest.TestCase):
    """植物設定全部完成之前不能自動澆水。"""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        for module, name, value in ((cam, "PHOTO_DIR", Path(folder.name) / "photos"),
                                    (plant_id, "PLANT_FILE", Path(folder.name) / "plants.json")):
            patcher = patch.object(module, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.start()

    def start(self):
        """模擬啟動程式，土壤是乾的。"""
        self.pump = FakePump()
        self.c = WateringController(FakeSensor(10), self.pump, (DRY, WET), **setup_options(0))
        self.web = create_app([self.c]).test_client()

    def runs(self):
        self.c._next_read = 0
        self.c.step()
        return len(self.pump.runs)

    def test_photo_and_identification_alone_do_not_start_watering(self):
        """拍照後、辨識失敗、辨識成功但還沒確認、重新啟動，都不能開始澆水。"""
        self.assertEqual(self.runs(), 0)
        self.web.post("/api/pots/1/photo", data=JPEG, content_type="image/jpeg")
        self.assertEqual(self.runs(), 0)
        found = {"found": True, "name": "黃金葛", "scientific_name": "", "confidence": "high"}
        for result, code in ((plant_id.IdentifyError("忙碌"), 503), (found, 200)):
            with patch.object(plant_id.GeminiIdentifier, "identify", side_effect=[result]):
                self.assertEqual(self.web.post("/api/pots/1/identify", json={}).status_code, code)
            self.assertEqual(self.runs(), 0)
        self.start()
        self.assertEqual(self.runs(), 0)
        self.assertTrue(self.c.status()["waiting"])
        self.assertEqual(self.web.post("/api/pots/1/plant", json={"name": " "}).status_code, 400)
        self.assertEqual(self.runs(), 0)

    def test_finish_or_skip_starts_and_is_remembered(self):
        for path, body in (("finish", {"profile": "normal"}), ("auto", {"enabled": True})):
            with self.subTest(path=path):
                if path == "finish":
                    self.assertEqual(self.web.post("/api/pots/1/finish", json={"profile": "normal"}).status_code, 409)
                    self.web.post("/api/pots/1/plant", json={"name": "虎尾蘭"})
                    self.assertEqual(self.runs(), 0)  # 確認名稱後還要看建議
                    self.start()
                self.assertEqual(self.runs(), 0)
                self.assertEqual(self.web.post(f"/api/pots/1/{path}", json=body).status_code, 200)
                self.assertEqual(self.runs(), 1)
                self.start()
                self.assertEqual(self.runs(), 1)
            plant_id.PLANT_FILE.unlink(missing_ok=True)
            self.start()

    def test_profile_changes_limits_only_after_confirmation(self):
        def runs(percent):
            self.c._sensor.percent, self.c._last_watered = percent, None
            before = len(self.pump.runs)
            return self.runs() - before
        self.web.post("/api/pots/1/plant", json={"name": "仙人掌"})
        for bad in ({}, [], {"profile": "swamp"}, {"profile": None}, {"profile": []},
                    {"profile": "ai"}):  # 還沒有 AI 的數字
            self.assertEqual(self.web.post("/api/pots/1/finish", json=bad).status_code, 400)
        self.assertEqual(self.c.status()["threshold"], 35)
        plant_id.update_plant(0, "仙人掌", care={"limits": {"low": 13, "high": 52}})
        for profile, dry, ok, wet in (("ai", 12, 14, 53), ("dry", 19, 21, 61), ("moist", 49, 51, 91),
                                      ("normal", 34, 36, 86)):
            with self.subTest(profile=profile):
                r = self.web.post("/api/pots/1/finish", json={"profile": profile})
                self.assertEqual(r.status_code, 200)
                self.start()  # 重新啟動後仍然有效
                self.assertEqual([runs(dry), runs(ok), runs(wet)], [1, 0, 0])
                self.assertFalse(self.c.request_manual()[0])  # 太濕時手動也不行

    def test_new_plant_resets_profile(self):
        self.web.post("/api/pots/1/plant", json={"name": "蕨"})
        self.web.post("/api/pots/1/finish", json={"profile": "moist"})
        self.assertEqual(self.c.status()["threshold"], 50)
        self.web.post("/api/pots/1/plant", json={"name": "仙人掌"})
        self.assertEqual(self.c.status()["threshold"], 35)
        self.assertEqual(plant_id.load_limits(0), (35, 85))

    def test_ai_limits_are_kept_safe(self):
        for given, expected in (((22, 70), (22, 70)), ((0, 100), (10, 90)), ((1, 5), (10, 50)),
                                ((54, 60), (35, 60)), ((80, 95), (55, 90)), ((48, 50), (25, 50))):
            self.assertEqual(plant_id.safe_limits(*given), expected)
        for bad in ((70, 20), (50, 50), (-5, 60), (20, 101), ("20", "70"), (None, 60),
                    (20.5, 70), (True, 60), (0, 0)):
            self.assertIsNone(plant_id.safe_limits(*bad), bad)
        for low in range(0, 100):
            for high in range(low + 1, 101):
                a, b = plant_id.safe_limits(low, high)
                self.assertTrue(10 <= a <= 55 and 50 <= b <= 90 and b - a >= 25, (low, high, a, b))

    def test_damaged_limits_fall_back_to_normal(self):
        for saved in ([1], ["a", "b"], "20,60", [90, 10], None):
            plant_id.save_plant(0, "黃金葛")
            plant_id.update_plant(0, "黃金葛", limits=saved)
            self.assertEqual(plant_id.load_limits(0), (35, 85))

    def test_changing_plant_after_setup_keeps_watering(self):
        self.web.post("/api/pots/1/plant", json={"name": "虎尾蘭"})
        self.web.post("/api/pots/1/finish", json={"profile": "normal"})
        self.web.post("/api/pots/1/plant", json={"name": "黃金葛"})
        self.start()
        self.assertEqual(self.runs(), 1)

    def test_plant_saved_by_older_version_counts_as_done(self):
        plant_id.PLANT_FILE.write_text('{"CH0": {"name": "黃金葛", "scientific_name": ""}}',
                                       encoding="utf-8")
        self.start()
        self.assertEqual(self.runs(), 1)
        self.assertEqual(self.web.get("/").status_code, 200)

    def test_emergency_stop_still_wins_after_setup(self):
        self.c.emergency_stop()
        self.c.finish_setup()
        self.assertEqual(self.runs(), 0)

    def test_manual_watering_still_works(self):
        self.assertTrue(self.c.request_manual()[0])
        self.assertEqual(self.runs(), 1)
        self.assertTrue(self.c.status()["waiting"])


class PumpTest(unittest.TestCase):
    def test_time_is_capped(self):
        output = FakeOutput()
        with patch.object(config, "MAX_PUMP_SECONDS", 0.1):
            self.assertLess(Pump(output=output).run(60), 1)
        self.assertTrue(output.was_on)
        self.assertFalse(output.active)

    def test_stop_interrupts(self):
        output = FakeOutput()
        pump = Pump(output=output)
        threading.Timer(0.1, pump.stop).start()
        self.assertLess(pump.run(5), 2)
        self.assertFalse(output.active)


class SensorTest(unittest.TestCase):
    def test_percent(self):
        self.assertEqual(raw_to_percent(550, 800, 300), 50)
        self.assertEqual(raw_to_percent(550, 300, 800), 50)
        self.assertEqual(raw_to_percent(1000, 800, 300), 0)

    def test_bad_samples(self):
        for bad in ([0] * 5, [1023] * 5, [300, 500, 700]):
            with self.assertRaises(SensorError):
                check_samples(bad)

    def test_mcp3008_protocol(self):
        class FakeSpi:
            def xfer2(self, data):
                self.sent = data
                return [0, 0b10, 0b00000001]
        sensor = SoilSensor.__new__(SoilSensor)
        sensor._spi, sensor._channel = FakeSpi(), 1
        self.assertEqual(sensor.read_raw(), 513)
        self.assertEqual(sensor._spi.sent, [1, 0x90, 0])  # CH1


class ConfigTest(unittest.TestCase):
    def test_pump_is_active_high_and_starts_off(self):
        """HW-517 是 High 開、Low 關；設錯會讓水泵一啟動就持續抽水。"""
        from types import SimpleNamespace
        from unittest.mock import MagicMock
        gpiozero = SimpleNamespace(OutputDevice=MagicMock())
        with patch.dict(sys.modules, gpiozero=gpiozero):
            Pump(17)
        gpiozero.OutputDevice.assert_called_once_with(17, active_high=True, initial_value=False)

    def test_calibration_is_kept_per_channel(self):
        with tempfile.TemporaryDirectory() as folder, \
                patch.object(hardware, "CALIBRATION_FILE", Path(folder) / "c.json"):
            self.assertIsNone(hardware.load_calibration(0))
            hardware.save_calibration(0, 800, 300)
            hardware.save_calibration(1, 820, 310)
            self.assertEqual(hardware.load_calibration(0), (800, 300))
            self.assertEqual(hardware.load_calibration(1), (820, 310))


class SimulationTest(unittest.TestCase):
    def test_pots_dry_at_different_rates(self):
        slow, fast = (hardware.SimulatedSoil(rate) for rate in config.SIM_DRY_RATES)
        for soil in (slow, fast):
            soil._updated -= 10  # 假裝過了 10 秒
            soil._update()
        self.assertAlmostEqual(slow._moisture, 45 - 10 * config.SIM_DRY_RATES[0], delta=0.5)
        self.assertAlmostEqual(fast._moisture, 45 - 10 * config.SIM_DRY_RATES[1], delta=0.5)


class WebTest(unittest.TestCase):
    def setUp(self):
        self.controllers = [WateringController(FakeSensor(80), FakePump(), (DRY, WET))
                            for _ in range(2)]
        self.web = create_app(self.controllers).test_client()

    def test_api(self):
        web = self.web
        self.assertEqual(web.get("/").status_code, 200)
        self.assertEqual(web.post("/api/pots/1/water").status_code, 200)
        self.assertEqual(web.post("/api/pots/1/water").status_code, 409)
        self.assertEqual(web.get("/api/pots/1/water").status_code, 405)
        self.assertEqual(web.post("/api/pots/0/water").status_code, 404)
        self.assertEqual(web.post("/api/pots/3/water").status_code, 404)
        self.assertEqual(web.post("/api/pots/1/auto", json={"enabled": "no"}).status_code, 400)
        self.assertEqual(web.post("/api/pots/1/auto", json=[1]).status_code, 400)

    def test_calibration_api(self):
        def post(action):
            return self.web.post("/api/pots/1/calibration", json={"action": action}).status_code
        self.assertEqual([post(a) for a in ("bad", None, [])], [400] * 3)
        self.assertEqual(post("measure"), 409)
        self.assertEqual(post("start"), 200)
        states = [s["calibration"] for s in self.web.get("/api/status").get_json()]
        self.assertEqual(states[0]["step"], "dry")
        self.assertIsNone(states[1])
        self.assertEqual(post("finish"), 409)
        self.assertEqual(post("cancel"), 200)

    def test_pots_are_independent(self):
        self.web.post("/api/pots/2/water")
        for c in self.controllers:
            c.step()
        self.assertEqual([len(c._pump.runs) for c in self.controllers], [0, 1])
        self.web.post("/api/pots/1/auto", json={"enabled": False})
        self.assertEqual([s["auto"] for s in self.web.get("/api/status").get_json()], [False, True])

    def test_water_all_skips_busy_pot(self):
        self.web.post("/api/pots/1/water")
        first = self.web.post("/api/water")
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.get_json()["messages"], ["水泵正在運作中", "已開始手動澆水"])
        self.assertEqual(self.web.post("/api/water").status_code, 409)
        for c in self.controllers:
            c.step()
        self.assertEqual([len(c._pump.runs) for c in self.controllers], [1, 1])

    def test_page_matches_number_of_pots(self):
        """只有一盆時不顯示「全部澆水一次」，兩盆時才顯示。"""
        pots = [{"name": "植物 1", "channel": 0, "pump_pin": 17},
                {"name": "植物 2", "channel": 1, "pump_pin": 27}]
        for count in (1, 2):
            with self.subTest(count=count), patch.object(config, "POTS", pots[:count]):
                page = self.web.get("/").get_data(as_text=True)
                self.assertEqual("植物 2" in page, count == 2)
                self.assertEqual('id="waterAll"' in page, count == 2)

    def test_stop_affects_all_pots(self):
        self.web.post("/api/stop")
        self.assertEqual([s["auto"] for s in self.web.get("/api/status").get_json()], [False, False])


JPEG = b"\xff\xd8picture\xff\xd9"


class CameraTest(unittest.TestCase):
    """用小程式假裝 ffmpeg，測試真正的 Camera。"""

    def make(self, script, device="/dev/fake"):
        command = [sys.executable, "-c", "import sys, time\nout = sys.stdout.buffer\n" + script]
        for name, value in (("find_usb_camera", device), ("camera_command", command)):
            patcher = patch.object(cam, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        camera = cam.Camera()
        self.addCleanup(camera.close)
        return camera

    STREAM = """
for i in range(1000):
    data = b"\\xff\\xd8%04d\\xff\\xd9" % i
    out.write(data[:5]); out.flush(); time.sleep(0.01)
    out.write(data[5:]); out.flush()
"""

    def test_frames_are_complete_and_advance(self):
        camera = self.make(self.STREAM)
        first = camera.frame()
        time.sleep(0.2)
        second = camera.frame()
        for frame in (first, second):
            self.assertTrue(cam.is_jpeg(frame))
            self.assertEqual(len(frame), 8)
        self.assertGreater(second, first)

    def test_closes_when_nobody_is_watching_and_reopens(self):
        with patch.object(config, "CAMERA_IDLE_SECONDS", 0.1):
            camera = self.make(self.STREAM)
            camera.frame()
            process = camera._process
            self.assertIsNotNone(process.wait(5))
            self.assertTrue(cam.is_jpeg(camera.frame()))

    def test_errors_are_reported(self):
        with self.assertRaisesRegex(cam.CameraError, "找不到"):
            self.make("", device=None).frame()
        with self.assertLogs("camera", "WARNING") as logs, \
                self.assertRaisesRegex(cam.CameraError, "中斷"):
            self.make("sys.exit('Device busy')").frame()
        self.assertIn("Device busy", logs.output[0])
        with patch.object(config, "CAMERA_TIMEOUT", 0.3), \
                self.assertRaisesRegex(cam.CameraError, "沒有傳回畫面"):
            self.make("time.sleep(30)").frame()

    def test_recovers_after_usb_disconnect(self):
        """實測遇到的情況：C270 播放途中斷線，拔插後要能繼續。"""
        noise = "[mjpeg @ 0x1] unable to decode APP fields: Invalid data\\n"
        camera = self.make(f"out.write({JPEG!r}); out.flush(); time.sleep(0.3)\n"
                           f"sys.exit('{noise}ioctl(VIDIOC_DQBUF): No such device')")
        with self.assertLogs("camera", "WARNING") as logs:
            self.assertEqual(camera.frame(), JPEG)
            deadline = time.monotonic() + 5
            while camera._process and time.monotonic() < deadline:
                time.sleep(0.02)
        self.assertIn("No such device", logs.output[0])
        self.assertNotIn("APP fields", logs.output[0])
        with patch.object(cam, "find_usb_camera", return_value=None), \
                self.assertRaisesRegex(cam.CameraError, "找不到"):
            camera.frame()
        self.assertEqual(camera.frame(), JPEG)

    def test_missing_ffmpeg(self):
        camera = self.make("")
        with patch.object(cam, "camera_command", return_value=["no-such-program"]), \
                self.assertRaisesRegex(cam.CameraError, "ffmpeg"):
            camera.frame()


class PhotoTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        patcher = patch.object(cam, "PHOTO_DIR", Path(folder.name) / "photos")
        patcher.start()
        self.addCleanup(patcher.stop)
        controller = WateringController(FakeSensor(80), FakePump(), (DRY, WET))
        self.web = create_app([controller], camera=cam.SimulatedCamera()).test_client()

    def post(self, data, number=1):
        return self.web.post(f"/api/pots/{number}/photo", data=data,
                             content_type="image/jpeg").status_code

    def test_take_and_replace_photo(self):
        self.assertEqual(self.web.get("/api/pots/1/photo").status_code, 404)
        frame = self.web.get("/api/camera/frame")
        self.assertEqual(frame.mimetype, "image/jpeg")
        for data in (frame.data, JPEG):
            self.assertEqual(self.post(data), 200)
            with self.web.get("/api/pots/1/photo") as saved:
                self.assertEqual(saved.data, data)

    def test_bad_photo_keeps_the_old_one(self):
        self.post(JPEG)
        with patch.object(config, "MAX_PHOTO_BYTES", 100):
            self.assertEqual([self.post(d) for d in (b"", b"<html>", JPEG * 50)], [400] * 3)
        self.assertEqual(self.post(JPEG, number=2), 404)
        with self.web.get("/api/pots/1/photo") as saved:
            self.assertEqual(saved.data, JPEG)

    def test_camera_error_reaches_the_page(self):
        with patch.object(cam.SimulatedCamera, "frame", side_effect=cam.CameraError("沒接好")):
            r = self.web.get("/api/camera/frame")
        self.assertEqual((r.status_code, r.get_json()["message"]), (503, "沒接好"))


class IdentifyTest(unittest.TestCase):
    ANSWER = {"found": True, "name": "黃金葛", "scientific_name": "Epipremnum aureum",
              "confidence": "high"}

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        for module, name, value in ((cam, "PHOTO_DIR", self.folder / "photos"),
                                    (plant_id, "PLANT_FILE", self.folder / "plants.json"),
                                    (plant_id, "KEY_FILE", self.folder / "key.txt")):
            patcher = patch.object(module, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        controller = WateringController(FakeSensor(80), FakePump(), (DRY, WET))
        self.web = create_app([controller]).test_client()

    def set_up_photo_and_key(self):
        cam.save_photo(0, JPEG)
        plant_id.write_private(plant_id.KEY_FILE, "secret\n")

    def identify(self, reply, body=None):
        """假裝 Gemini 回應 reply（例外或 JSON），回傳 (狀態碼, 結果, 送出的要求)。"""
        if not isinstance(reply, Exception):
            reply = io.BytesIO(json.dumps(reply).encode())
        with patch("urllib.request.urlopen", side_effect=[reply] * 4) as urlopen, \
                patch.object(config, "GEMINI_RETRY_SECONDS", 0):
            r = self.web.post("/api/pots/1/identify", json=body or {})
        return r.status_code, r.get_json(), urlopen.call_args

    def gemini(self, answer):
        return {"candidates": [{"content": {"parts": [
            {"text": "思考", "thought": True}, {"text": json.dumps(answer)}]}}]}

    def test_identify_sends_photo_and_does_not_save(self):
        self.set_up_photo_and_key()
        code, data, call = self.identify(self.gemini(self.ANSWER), {"exclude": ["綠蘿"]})
        self.assertEqual((code, data), (200, {"ok": True, **self.ANSWER}))
        request = call.args[0]
        self.assertEqual(request.get_header("X-goog-api-key"), "secret")
        self.assertNotIn("secret", request.full_url)
        image, text = json.loads(request.data)["contents"][0]["parts"]
        self.assertEqual(plant_id.base64.b64decode(image["inline_data"]["data"]), JPEG)
        self.assertIn("綠蘿", text["text"])
        self.assertEqual(plant_id.load_plants(), {})

    def test_works_without_key_or_photo(self):
        self.assertEqual(self.web.get("/").status_code, 200)
        self.assertEqual(self.web.post("/api/pots/1/identify", json={}).status_code, 409)
        cam.save_photo(0, JPEG)
        r = self.web.post("/api/pots/1/identify", json={})
        self.assertEqual(r.status_code, 503)
        self.assertIn("金鑰", r.get_json()["message"])
        self.assertEqual(self.web.post("/api/pots/1/plant", json={"name": "虎尾蘭"}).status_code, 200)

    def test_failures_are_explained(self):
        self.set_up_photo_and_key()

        def http(code, body=b""):
            return urllib.error.HTTPError("url", code, "", {}, io.BytesIO(body))
        cases = [(http(400, b"API_KEY_INVALID"), "金鑰"), (http(403), "金鑰"), (http(429), "額度"),
                 (http(503), "忙碌"), (http(400), "400"), (TimeoutError(), "太久"),
                 (urllib.error.URLError(TimeoutError()), "太久"),
                 (urllib.error.URLError("no network"), "網路"), ({}, "沒有得到"),
                 (self.gemini("不是物件"), "沒有得到"), (self.gemini({"found": True}), "沒有得到")]
        for reply, expected in cases:
            with self.subTest(expected=expected), self.assertLogs("plant_id", "WARNING") as logs:
                code, data, _ = self.identify(reply)
                self.assertEqual(code, 503)
                self.assertIn(expected, data["message"])
                self.assertNotIn("secret", "".join(logs.output))

    def test_busy_model_is_retried_then_replaced(self):
        def http(code):
            if code == "timeout":
                return TimeoutError("The read operation timed out")
            return urllib.error.HTTPError("url", code, "", {}, io.BytesIO())
        main, backup = config.GEMINI_MODEL, config.GEMINI_BACKUP_MODEL
        cases = [([503], [main, main]), ([503, 503], [main, main, backup]), ([429], [main, backup]),
                 ([404], [main, backup]), (["timeout"], [main, backup]),
                 ([503, "timeout"], [main, main, backup]), ([503, 503, 503], [main, main, backup, backup])]
        self.set_up_photo_and_key()
        for codes, models in cases:
            answer = io.BytesIO(json.dumps(self.gemini(self.ANSWER)).encode())
            with self.subTest(codes=codes), self.assertLogs("plant_id", "WARNING"), \
                    patch("time.sleep") as sleep, \
                    patch("urllib.request.urlopen", side_effect=[*map(http, codes), answer]) as urlopen:
                r = self.web.post("/api/pots/1/identify", json={})
                self.assertEqual(r.get_json()["name"], "黃金葛")
                used = [c.args[0].full_url.split("/")[-1].split(":")[0] for c in urlopen.call_args_list]
                self.assertEqual(used, models)
                self.assertLessEqual(sleep.call_count, 2)

    def test_no_retry_when_it_cannot_help(self):
        self.set_up_photo_and_key()
        for error in (urllib.error.HTTPError("url", 403, "", {}, io.BytesIO()),
                      urllib.error.URLError("no network")):
            with self.assertLogs("plant_id", "WARNING"), \
                    patch("urllib.request.urlopen", side_effect=error) as urlopen:
                self.web.post("/api/pots/1/identify", json={})
                self.assertEqual(urlopen.call_count, 1)

    CARE = {**{field: f"{field} 建議" for field in plant_id.CARE_FIELDS}}
    LIMITS = {"low": 22, "high": 70, "limits_reason": "葉子會存水", "used_reference": True}

    def care(self, reply, articles=(), offline=False):
        with patch("plant_wiki.find_articles", return_value=(list(articles), offline)), \
                patch("urllib.request.urlopen", side_effect=reply if callable(reply) else [
                io.BytesIO(json.dumps(reply).encode())]) as urlopen:
            r = self.web.post("/api/pots/1/care", json={})
        return r.status_code, r.get_json(), urlopen.call_args

    def test_title_defaults_to_plant_and_can_be_renamed(self):
        def title():
            name = self.web.get("/api/status").get_json()[0]["name"]
            self.assertIn(f"<h2>{name}</h2>", self.web.get("/").get_data(as_text=True))
            self.assertEqual(pot_name(config.POTS[0]), name)  # 重新啟動後使用的名稱
            return name

        def post(path, name):
            return self.web.post(f"/api/pots/1/{path}", json={"name": name}).status_code
        post("plant", "黃金葛")
        self.assertEqual(title(), "黃金葛")
        plant_id.update_plant(0, "黃金葛", care=self.CARE)
        self.assertEqual(post("name", " 小綠 "), 200)
        self.assertEqual(title(), "小綠")
        self.assertEqual(plant_id.load_plant(0)["name"], "黃金葛")
        self.assertEqual(plant_id.load_plant(0)["care"], self.CARE)
        self.assertEqual([post("name", n) for n in (None, 1, "長" * 41)], [400] * 3)
        post("plant", "虎尾蘭")
        self.assertEqual(title(), "小綠")
        post("name", "")
        self.assertEqual(title(), "虎尾蘭")

    def test_rename_before_identifying(self):
        self.web.post("/api/pots/1/name", json={"name": "陽台"})
        self.assertIsNone(plant_id.load_plant(0))
        self.assertFalse(plant_id.setup_done(0))
        self.assertEqual(pot_name(config.POTS[0]), "陽台")

    def test_care_advice_is_saved_until_plant_changes(self):
        self.set_up_photo_and_key()
        self.assertEqual(self.web.post("/api/pots/1/care", json={}).status_code, 409)
        self.web.post("/api/pots/1/plant", json={"name": "黃金葛"})
        article = {"title": "條目", "url": "https://zh.wikipedia.org/wiki/x", "text": "喜歡潮濕"}
        answer = {"known": True, **self.CARE, **self.LIMITS}
        code, data, call = self.care(self.gemini(answer), [article])
        expected = {**self.CARE, "limits": {
            "low": 22, "high": 70, "reason": "葉子會存水",
            "sources": [{"title": "條目", "url": article["url"]}], "offline": False}}
        self.assertEqual((code, data["care"]), (200, expected))
        parts = json.loads(call.args[0].data)["contents"][0]["parts"]
        self.assertEqual(len(parts), 1)  # 只傳名稱，不傳照片
        self.assertIn("黃金葛", parts[0]["text"])
        self.assertIn("喜歡潮濕", parts[0]["text"])
        self.assertEqual(plant_id.load_plant(0)["care"], expected)
        # AI 說沒有用到百科時，不能列出來源
        for changes, articles in (({"used_reference": False}, [article]), ({}, [])):
            care = self.care(self.gemini({**answer, **changes}), articles)[1]["care"]
            self.assertEqual(care["limits"]["sources"], [])
        care = self.care(self.gemini(answer), offline=True)[1]["care"]
        self.assertTrue(care["limits"]["offline"])
        self.web.post("/api/pots/1/plant", json={"name": "虎尾蘭"})
        self.assertNotIn("care", plant_id.load_plant(0))

    def test_care_failures(self):
        self.set_up_photo_and_key()
        self.web.post("/api/pots/1/plant", json={"name": "桌子"})
        for answer, expected in (({"known": False, **self.CARE}, "不認識"),
                                 ({"known": True, **self.CARE, "watering": " "}, "不認識")):
            code, data, _ = self.care(self.gemini(answer))
            self.assertEqual(code, 503)
            self.assertIn(expected, data["message"])
        odd = self.care(self.gemini({"known": True, **self.CARE, **self.LIMITS, "low": "很乾"}))[1]
        self.assertIsNone(odd["care"]["limits"])  # 數字不能用，但文字建議仍可顯示
        plant_id.save_plant(0, "桌子")
        with self.assertLogs("plant_id", "WARNING"):
            self.assertIn("沒有得到", self.care({})[1]["message"])

        def change_plant(*args, **kwargs):  # 等待回答時，另一支手機換了植物
            plant_id.save_plant(0, "虎尾蘭")
            return io.BytesIO(json.dumps(self.gemini({"known": True, **self.CARE})).encode())
        self.assertEqual(self.care(change_plant)[0], 409)
        self.assertNotIn("care", plant_id.load_plant(0))

    def test_no_plant_in_photo(self):
        self.set_up_photo_and_key()
        empty = {"found": False, "name": "", "scientific_name": "", "confidence": "low"}
        self.assertFalse(self.identify(self.gemini(empty))[1]["found"])

    def test_save_plant(self):
        def post(body, number=1):
            return self.web.post(f"/api/pots/{number}/plant", json=body).status_code
        self.assertEqual(post({"name": " <b>黃金葛 ", "scientific_name": "E. aureum"}), 200)
        self.assertEqual([post(b) for b in ({}, [], {"name": " "}, {"name": 1}, {"name": "長" * 41})],
                         [400] * 5)
        self.assertEqual(post({"name": "黃金葛"}, number=2), 404)
        self.assertEqual(plant_id.load_plants(),
                         {"CH0": {"name": "<b>黃金葛", "scientific_name": "E. aureum", "done": True}})
        self.assertIn("&lt;b&gt;黃金葛", self.web.get("/").get_data(as_text=True))

    def test_bad_exclude(self):
        for exclude in ("x", [1], ["x"] * 11):
            self.assertEqual(
                self.web.post("/api/pots/1/identify", json={"exclude": exclude}).status_code, 400)

    def test_key_setup_saves_only_working_key(self):
        def run(reply):
            with patch("builtins.input", return_value=" new-key "), patch("builtins.print"), \
                    patch("urllib.request.urlopen", side_effect=[reply]):
                plant_id.main()
        with self.assertLogs("plant_id", "WARNING"):
            run(urllib.error.HTTPError("url", 403, "", {}, io.BytesIO()))
        self.assertEqual(plant_id.load_key(), "")
        run(io.BytesIO(b"{}"))
        self.assertEqual(plant_id.load_key(), "new-key")
        self.assertEqual(plant_id.KEY_FILE.stat().st_mode & 0o077, 0)

    def test_private_files_are_not_uploaded(self):
        ignored = (Path(plant_id.__file__).parent / ".gitignore").read_text(encoding="utf-8").split()
        for name in ("gemini_key.txt", "plants.json", "photos/", "*.tmp", "https_key.pem", "https_cert.pem"):
            self.assertIn(name, ignored)


class VoiceTest(unittest.TestCase):
    SENTENCES = {
        "stop": "停止澆水 停 快停 停下來 不要澆了 別再澆了 關掉水泵 把水關掉 關閉自動澆水 "
                "可以停止澆水嗎 停止澆水好嗎 水停不下來 不用澆了 幫我澆水然後停止",
        "water": "幫我澆水 澆水 請幫我澆水。 幫黃金葛澆水 可以幫我澆水嗎？ 現在幫我澆水 我要澆水 "
                 "開始澆水 澆一次水 幫我給植物澆點水 這盆幫我澆水 能不能幫我澆水 幫我澆花",
        "status": "現在濕度多少 目前濕度 需要澆水嗎 要不要澆水 現在可以澆水嗎 該澆水了嗎 土乾了嗎",
        "question": "這株要放哪裡 多久澆一次水 為什麼停止澆水 什麼時候該停止澆水 澆水了嗎 澆水？ "
                    "幫我澆水了嗎 要幫我澆水嗎 怎麼幫它澆水 如果我說幫我澆水會怎樣 冬天需要澆水嗎 "
                    "幫植物澆水好嗎 昨天有澆水嗎 葉子變黃怎麼辦 它喜歡什麼濕度 葉子停止生長",
        "unclear": "澆水十秒 昨天澆水 他說幫我澆水 幫虎尾蘭澆水 不要停 。",
        "auto": "開啟自動澆水 恢復自動澆水",
    }

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        for name in ("PLANT_FILE", "KEY_FILE"):
            patcher = patch.object(plant_id, name, Path(folder.name) / name)
            patcher.start()
            self.addCleanup(patcher.stop)
        plant_id.save_plant(0, "黃金葛", "Epipremnum aureum", done=True)
        self.make(50)

    def make(self, percent):
        self.sensor, self.pump = FakeSensor(percent), FakePump()
        self.c = WateringController(self.sensor, self.pump, (DRY, WET), name="黃金葛")
        self.c.step()
        self.pump.runs.clear()
        self.web = create_app([self.c]).test_client()

    def ask(self, text):
        r = self.web.post("/api/pots/1/ask", json={"text": text})
        self.c.step()
        return r.status_code, r.get_json()["message"]

    def test_understands_sentences(self):
        for intent, sentences in self.SENTENCES.items():
            for text in sentences.split():
                with self.subTest(text=text):
                    self.assertEqual(voice.understand(text, ["黃金葛"]), intent)
        for text in ("怎麼還不停", "為什麼水還沒停", "停止了嗎"):  # 正在抽水時寧可停下
            self.assertEqual(voice.understand(text, pumping=True), "stop")

    def test_only_water_commands_run_the_pump(self):
        for intent, sentences in self.SENTENCES.items():
            for text in sentences.split():
                with self.subTest(text=text), patch("urllib.request.urlopen", side_effect=AssertionError):
                    self.make(50)
                    self.ask(text)
                    self.assertEqual(self.pump.runs, [config.MANUAL_SECONDS] if intent == "water" else [])

    def test_water_follows_the_same_limits(self):
        self.assertEqual(self.ask("幫我澆水")[0], 200)
        code, message = self.ask("幫我澆水")
        self.assertEqual((code, len(self.pump.runs)), (409, 1))
        self.assertIn("滲透", message)
        self.make(config.WET_LIMIT)
        self.assertIn("上限", self.ask("幫我澆水")[1])
        self.make(50)
        self.c.start_calibration()
        self.assertIn("校正", self.ask("幫我澆水")[1])
        self.assertEqual(self.pump.runs, [])

    def test_stop_works_at_once_while_gemini_is_slow(self):
        plant_id.write_private(plant_id.KEY_FILE, "secret")
        output, waiting, release = FakeOutput(), threading.Event(), threading.Event()
        self.c = WateringController(FakeSensor(50), Pump(output=output), (DRY, WET))
        app = create_app([self.c])

        def slow(*args, **kwargs):
            waiting.set()
            release.wait(5)
            raise urllib.error.URLError("no network")
        with patch("urllib.request.urlopen", side_effect=slow), self.assertLogs("plant_id", "WARNING"):
            question = threading.Thread(target=lambda: app.test_client().post(
                "/api/pots/1/ask", json={"text": "葉子變黃怎麼辦"}))
            question.start()
            self.assertTrue(waiting.wait(2))
            self.c.request_manual()
            pumping = threading.Thread(target=self.c.step)
            start = time.monotonic()
            pumping.start()
            while not output.active and time.monotonic() - start < 2:
                time.sleep(0.01)
            self.assertTrue(output.active)
            r = app.test_client().post("/api/pots/1/ask", json={"text": "停止澆水"})
            pumping.join(2)
            self.assertLess(time.monotonic() - start, 1)
            self.assertFalse(output.active)
            release.set()
            question.join(2)
        self.assertEqual(r.status_code, 200)
        self.assertFalse(self.c.status()["auto"])

    def test_status_sentences(self):
        self.assertIn("50%，不需要澆水", self.ask("現在濕度多少")[1])
        self.make(10)
        self.assertIn("等水滲透", self.ask("現在濕度多少")[1])
        self.make(config.WET_LIMIT)
        self.assertIn("不能再澆水", self.ask("現在濕度多少")[1])
        self.make(None)
        self.assertIn("沒有可靠", self.ask("現在濕度多少")[1])

    def test_questions(self):
        self.assertIn("金鑰", self.ask("葉子變黃怎麼辦")[1])
        plant_id.write_private(plant_id.KEY_FILE, "secret")
        care = {field: f"{field} 建議" for field in plant_id.CARE_FIELDS}
        plant_id.update_plant(0, "黃金葛", care=care)
        with patch("urllib.request.urlopen", side_effect=AssertionError):  # 不必等 Gemini
            self.assertEqual(self.ask("這株要放哪裡"), (200, "placement 建議"))
            self.assertEqual(self.ask("多久澆一次水"), (200, "watering 建議"))
        reply = {"candidates": [{"content": {"parts": [{"text": json.dumps({"answer": "先檢查\n根部"})}]}}]}
        with patch("urllib.request.urlopen", side_effect=[io.BytesIO(json.dumps(reply).encode())]) as urlopen:
            self.assertEqual(self.ask("葉子變黃怎麼辦"), (200, "先檢查 根部"))
        sent = json.loads(urlopen.call_args.args[0].data)["contents"][0]["parts"][0]["text"]
        for text in ("葉子變黃怎麼辦", "黃金葛", "50%"):
            self.assertIn(text, sent)
        with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("x")), \
                self.assertLogs("plant_id", "WARNING"):
            self.assertIn("caution 建議", self.ask("葉子變黃怎麼辦")[1])
            code, message = self.ask("會開花嗎")
        self.assertEqual(code, 503)
        self.assertIn("網路", message)

    def test_bad_requests(self):
        for body in (None, [], {}, {"text": 1}, {"text": " "}, {"text": "停" * (voice.MAX_TEXT + 1)}):
            self.assertEqual(self.web.post("/api/pots/1/ask", json=body).status_code, 400)
        self.assertEqual(self.web.post("/api/pots/2/ask", json={"text": "停"}).status_code, 404)

    def test_auto_watering_can_be_announced(self):
        seen = []
        for percent, manual in ((10, False), (50, True)):
            self.make(50)
            self.c = WateringController(FakeSensor(percent), self.pump, (DRY, WET))
            self.pump.run = lambda seconds: seen.append(self.c.status()["auto_pumping"]) or seconds
            if manual:
                self.c.request_manual()
            self.c.step()
            self.assertFalse(self.c.status()["auto_pumping"])
        self.assertEqual(seen, [True, False])


class RecordTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        for module, name in ((cam, "PHOTO_DIR"), (plant_id, "PLANT_FILE")):
            patcher = patch.object(module, name, Path(folder.name) / name)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.now = 1000.0
        self.sensor = FakeSensor(80)
        self.c = WateringController(self.sensor, FakePump(), (DRY, WET), lambda: self.now, name="植物 1")
        self.web = create_app([self.c]).test_client()

    def events(self, error=False):
        """取出並清空目前的紀錄，由舊到新。"""
        found = [e["text"] for e in reversed(self.c.status()["events"]) if e["error"] == error]
        self.c._events.clear()
        return found

    def post(self, path, body):
        self.assertEqual(self.web.post(f"/api/pots/1/{path}", json=body).status_code, 200)
        return self.events()

    def test_changes_are_recorded_with_old_and_new(self):
        rubber = {"name": "橡皮樹", "scientific_name": "Ficus elastica"}
        self.assertEqual(self.post("plant", rubber), ["植物種類設定為「橡皮樹（Ficus elastica）」"])
        self.assertEqual(self.post("plant", rubber), [])
        self.assertEqual(self.post("name", {"name": "小綠"}), ["名稱由「橡皮樹」改為「小綠」"])
        self.assertEqual(self.post("name", {"name": "小綠"}), [])
        self.assertEqual(self.post("finish", {"profile": "dry"}),
                         ["澆水設定由「低於 35% 澆水、85% 停止」改為「低於 20% 澆水、60% 停止」"])
        self.assertEqual(self.post("finish", {"profile": "dry"}), [])
        self.assertEqual(self.post("auto", {"enabled": False}), ["自動澆水由「開啟」改為「關閉」"])
        self.assertEqual(self.post("auto", {"enabled": False}), [])
        self.assertEqual(self.post("plant", {"name": "虎尾蘭"})[0],
                         "植物種類由「橡皮樹（Ficus elastica）」改為「虎尾蘭」")
        for data, expected in ((JPEG, ["新增植物照片"]), (JPEG, []),
                               (b"\xff\xd8other\xff\xd9", ["更換植物照片"])):
            self.web.post("/api/pots/1/photo", data=data)
            self.assertEqual(self.events(), expected)

    def test_stop_records_auto_only_when_it_was_on(self):
        self.c.emergency_stop()
        self.assertEqual(self.events(), ["緊急停止", "自動澆水由「開啟」改為「關閉」"])
        self.c.emergency_stop()
        self.assertEqual(self.events(), ["緊急停止"])

    def test_calibration_records_old_and_new(self):
        def calibrate(*percents):
            self.c.start_calibration()
            for percent in percents:
                self.sensor.percent = percent
                self.c.measure_calibration()
                for _ in range(config.CALIBRATION_READS):
                    self.c.step()
        calibrate(10, 90)
        self.assertIn("校正成功，由「乾 800、濕 300」改為「乾 750、濕 350」", self.events())
        self.c.finish_calibration()
        calibrate(50, 50)
        self.assertEqual(len(self.events(error=True)), 1)

    def test_problems_are_recorded_once_as_errors(self):
        def tick(percent, seconds=config.READ_INTERVAL):
            self.sensor.percent = percent
            self.now += seconds
            self.c.step()
        for percent in (None, None, 80, None, 80, 80, 80):  # 恢復穩定前又異常，算同一次
            tick(percent)
        self.assertEqual(self.events(error=True), ["感測器異常：測試故障"])
        tick(None)
        self.assertEqual(len(self.events(error=True)), 1)
        for _ in range(config.RECOVERY_READS):
            tick(80)
        for _ in range(config.MAX_AUTO_TRIES + 3):
            tick(10, config.SOAK_SECONDS + 1)
        self.assertEqual(self.events(error=True), ["連續澆水 3 次仍過乾，已鎖定自動澆水"])
        self.c.set_auto(True)
        self.assertEqual(self.events(), ["解除自動澆水鎖定"])


class WikiTest(unittest.TestCase):
    def page(self, **changes):
        return {"query": {"pages": [{
            "title": "黃金葛", "fullurl": "https://zh.wikipedia.org/wiki/x",
            "extract": "簡介\n\n\n== 栽培 ==\n土乾再澆\n=== 溫度 ===\n怕冷\n\n== 文化 ==\n無關內容",
            **changes}]}}

    def fetch(self, reply):
        if not isinstance(reply, Exception):
            reply = io.BytesIO(json.dumps(reply).encode())
        with patch("urllib.request.urlopen", side_effect=[reply]):
            return plant_wiki.fetch_article("zh", "a|b")

    def test_keeps_only_useful_sections(self):
        article = self.fetch(self.page())
        self.assertEqual((article["title"], article["url"]),
                         ("黃金葛", "https://zh.wikipedia.org/wiki/x"))
        for text in ("簡介", "土乾再澆", "怕冷"):
            self.assertIn(text, article["text"])
        self.assertNotIn("無關內容", article["text"])

    def test_unusable_pages(self):
        for changes in ({"missing": True}, {"pageprops": {"disambiguation": ""}},
                        {"extract": ""}, {"fullurl": "javascript:alert(1)"}):
            self.assertIsNone(self.fetch(self.page(**changes)))
        for reply in ({}, TimeoutError(), urllib.error.URLError("no network")):
            with self.assertLogs("plant_wiki", "WARNING"), self.assertRaises(plant_wiki.WikiError):
                self.fetch(reply)

    def test_search_order(self):
        with patch.object(plant_wiki, "fetch_article", return_value=None) as fetch:
            self.assertEqual(plant_wiki.find_articles("黃金葛", "Epipremnum aureum"), ([], False))
        self.assertEqual([c.args for c in fetch.call_args_list], [
            ("zh", "Epipremnum aureum"), ("zh", "黃金葛"), ("en", "Epipremnum aureum")])

    def test_connection_failure_is_reported_once(self):
        for results, expected, calls in (([plant_wiki.WikiError()], ([], True), 1),
                                         (["條目", plant_wiki.WikiError()], (["條目"], False), 2)):
            with patch.object(plant_wiki, "fetch_article", side_effect=results) as fetch:
                self.assertEqual(plant_wiki.find_articles("黃金葛", "E. aureum"), expected)
                self.assertEqual(fetch.call_count, calls)

    def test_waits_when_asked_to_slow_down(self):
        def busy(wait):
            return urllib.error.HTTPError("url", 429, "", {"Retry-After": wait}, io.BytesIO())
        page = io.BytesIO(json.dumps(self.page()).encode())
        with patch("urllib.request.urlopen", side_effect=[busy("3"), page]), \
                patch("time.sleep") as sleep:
            self.assertIsNotNone(plant_wiki.fetch_article("zh", "a"))
        sleep.assert_called_once_with(3)
        for replies in ([busy("600")], [busy("3"), busy("3")]):
            with patch("urllib.request.urlopen", side_effect=replies), patch("time.sleep"), \
                    self.assertLogs("plant_wiki", "WARNING"), self.assertRaises(plant_wiki.WikiError):
                plant_wiki.fetch_article("zh", "a")


class DemoTest(unittest.TestCase):
    """展示按鈕只假造硬體與網路，訊息要由原本的程式產生。"""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        for module, name, value in ((cam, "PHOTO_DIR", Path(folder.name)),
                                    (plant_id, "PLANT_FILE", Path(folder.name) / "plants.json"),
                                    (config, "GEMINI_RETRY_SECONDS", 0)):
            patcher = patch.object(module, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.now = 1000.0
        self.soil, self.pump = demo.DemoSoil(0), FakePump()
        self.c = WateringController(self.soil, self.pump, (DRY, WET), lambda: self.now)
        self.demo = demo.Demo([self.c])
        self.addCleanup(self.demo.close)
        self.web = create_app([self.c], True, self.demo.camera, self.demo.identifier, self.demo).test_client()
        cam.save_photo(0, JPEG)
        plant_id.save_plant(0, "橡皮樹")

    def press(self, key):
        reply = self.web.post("/api/demo", json={"key": key})
        self.assertEqual(reply.status_code, 200, reply.json)
        return reply.json

    def step(self, times=1, seconds=config.READ_INTERVAL):
        for _ in range(times):
            self.now += seconds
            self.c.step()
        return self.c.status()

    def test_not_available_on_real_hardware(self):
        web = create_app([self.c]).test_client()
        self.assertEqual(web.post("/api/demo", json={"key": "raw_high"}).status_code, 404)
        self.assertNotIn("異常展示", web.get("/").text)
        self.assertIn("異常展示", self.web.get("/").text)

    def test_bad_requests(self):
        for body in ({}, {"key": "nothing"}, {"key": []}, {"key": "wet", "pot": 2}, []):
            self.assertEqual(self.web.post("/api/demo", json=body).status_code, 400)

    def test_sensor_faults_are_detected_and_recover(self):
        for key, text in (("raw_high", "1023 超出"), ("raw_low", "0 超出"), ("loose", "跳動過大"),
                          ("spi", "感測器異常")):
            self.press(key)
            status = self.step()
            self.assertIn(text, status["error"])
            self.assertTrue(status["fault"])
            self.assertIn("感測器異常", status["events"][0]["text"])
            self.assertEqual(sum("感測器異常" in e["text"] for e in status["events"]), 1)
            self.c._events.clear()
        self.press(None)
        self.assertIsNone(self.step(config.RECOVERY_READS)["error"])
        self.press("crash")
        with self.assertRaises(RuntimeError):
            self.step()

    def test_no_water_locks_and_reset_unlocks(self):
        self.c.set_auto(False)
        soak = config.SOAK_SECONDS
        self.press("no_water")
        self.assertTrue(self.step(config.MAX_AUTO_TRIES + 1)["locked"])
        self.assertEqual(len(self.pump.runs), config.MAX_AUTO_TRIES)
        self.press(None)
        self.assertEqual(config.SOAK_SECONDS, soak)
        self.assertFalse(self.step()["locked"])
        self.assertEqual(len(self.pump.runs), config.MAX_AUTO_TRIES)

    def test_dry_and_wet(self):
        self.press("wet")
        self.assertTrue(self.step()["too_wet"])
        self.assertFalse(self.c.request_manual()[0])
        self.press("dry")
        self.step()
        self.assertEqual(len(self.pump.runs), 1)

    def test_calibration_faults(self):
        self.press("uncalibrated")
        self.assertFalse(self.c.status()["calibrated"])
        self.press("cal_read")
        self.assertIn("量測失敗", self.step()["calibration"]["error"])
        self.press("cal_diff")
        self.step(config.CALIBRATION_READS)
        self.c.measure_calibration()
        self.assertIn("明顯大於", self.step(config.CALIBRATION_READS)["calibration"]["error"])
        self.press(None)
        status = self.c.status()
        self.assertIsNone(status["calibration"])
        self.assertTrue(status["calibrated"] and status["auto"])

    def test_camera_faults(self):
        for key, text in (("cam_missing", "找不到攝影機"), ("cam_drop", "中斷"), ("cam_ffmpeg", "缺少 ffmpeg"),
                          ("cam_frozen", "沒有傳回畫面")):
            self.press(key)
            with patch.object(config, "CAMERA_TIMEOUT", 0.3 if key == "cam_frozen" else 5):
                reply = self.web.get("/api/camera/frame")
            self.assertEqual(reply.status_code, 503)
            self.assertIn(text, reply.json["message"])
        self.press(None)
        self.assertEqual(self.web.get("/api/camera/frame").status_code, 200)

    def test_gemini_faults(self):
        with patch.object(demo.time, "sleep"):
            for key, text in (("ai_no_key", "尚未設定"), ("ai_bad_key", "金鑰無法使用"), ("ai_quota", "額度"),
                              ("ai_busy", "忙碌中"), ("ai_timeout", "太久沒有回應"), ("ai_network", "無法連線"),
                              ("ai_model", "找不到設定的"), ("ai_rejected", "錯誤 400"), ("ai_garbled", "沒有得到")):
                self.press(key)
                for path in ("identify", "care"):
                    reply = self.web.post(f"/api/pots/1/{path}", json={})
                    self.assertEqual(reply.status_code, 503)
                    self.assertIn(text, reply.json["message"])
        self.press("ai_no_plant")
        self.assertFalse(self.web.post("/api/pots/1/identify", json={}).json["found"])
        self.press("ai_unsure")
        self.assertEqual(self.web.post("/api/pots/1/identify", json={}).json["confidence"], "low")
        self.press("care_unknown")
        self.assertIn("不認識", self.web.post("/api/pots/1/care").json["message"])
        self.press("care_no_limits")
        self.assertIsNone(self.web.post("/api/pots/1/care").json["care"]["limits"])
        self.press("care_wiki")
        self.assertTrue(self.web.post("/api/pots/1/care").json["care"]["limits"]["offline"])
        self.press(None)
        self.assertTrue(self.web.post("/api/pots/1/care").json["care"]["limits"]["sources"])

    def test_offline_and_storage(self):
        self.press("offline")
        self.assertEqual(self.web.get("/api/status").status_code, 503)
        self.press("storage")
        self.assertEqual(self.web.get("/api/status").status_code, 200)
        self.assertEqual(self.web.post("/api/pots/1/photo", data=JPEG).status_code, 500)
        self.assertEqual(self.web.post("/api/pots/1/name", json={"name": "小綠"}).status_code, 500)
        self.press(None)
        self.assertEqual(self.web.post("/api/pots/1/name", json={"name": "小綠"}).status_code, 200)

    def test_every_button_can_be_pressed_in_any_order(self):
        for key in demo.SHOW:
            self.press(key)
        self.press(None)
        self.assertEqual((self.soil.fault, self.soil.held), (None, None))


if __name__ == "__main__":
    unittest.main()
