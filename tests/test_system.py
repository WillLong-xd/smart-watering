"""不需硬體的測試。在 smart_watering 資料夾執行：python -m unittest discover tests"""
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import config
from app import create_app
from controller import WateringController
import hardware
from hardware import Pump, SensorError, SoilSensor, check_samples, raw_to_percent

DRY, WET = 800, 300


class FakeSensor:
    def __init__(self, percent):
        self.percent = percent  # None 代表感測器故障

    def read_raw(self):
        if self.percent is None:
            raise SensorError("測試故障")
        return DRY + (WET - DRY) * self.percent / 100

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


if __name__ == "__main__":
    unittest.main()
