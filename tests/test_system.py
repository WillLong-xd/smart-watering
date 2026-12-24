"""不需硬體的測試。在 smart_watering 資料夾執行：python -m unittest discover tests"""
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import config
from app import create_app
from controller import WateringController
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


class FakeRelay:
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

    def test_manual_watering_and_cooldown(self):
        self.make(80)
        self.assertTrue(self.c.request_manual()[0])
        self.assertFalse(self.c.request_manual()[0])
        self.c.step()
        self.assertEqual(self.pump.runs, [config.MANUAL_SECONDS])
        self.assertFalse(self.c.request_manual()[0])
        self.now += config.MANUAL_COOLDOWN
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
        relay = FakeRelay()
        with patch.object(config, "MAX_PUMP_SECONDS", 0.1):
            self.assertLess(Pump(relay).run(60), 1)
        self.assertTrue(relay.was_on)
        self.assertFalse(relay.active)

    def test_stop_interrupts(self):
        relay = FakeRelay()
        pump = Pump(relay)
        threading.Timer(0.1, pump.stop).start()
        self.assertLess(pump.run(5), 2)
        self.assertFalse(relay.active)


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
        sensor._spi = FakeSpi()
        self.assertEqual(sensor.read_raw(), 513)
        self.assertEqual(sensor._spi.sent, [1, 0x80, 0])


class WebTest(unittest.TestCase):
    def test_api(self):
        c = WateringController(FakeSensor(80), FakePump(), (DRY, WET))
        web = create_app(c).test_client()
        self.assertEqual(web.get("/").status_code, 200)
        self.assertEqual(web.post("/api/water").status_code, 200)
        self.assertEqual(web.post("/api/water").status_code, 409)
        self.assertEqual(web.get("/api/water").status_code, 405)
        self.assertEqual(web.post("/api/auto", json={"enabled": "no"}).status_code, 400)
        self.assertEqual(web.post("/api/auto", json=[1]).status_code, 400)
        web.post("/api/auto", json={"enabled": False})
        self.assertFalse(web.get("/api/status").get_json()["auto"])


if __name__ == "__main__":
    unittest.main()
