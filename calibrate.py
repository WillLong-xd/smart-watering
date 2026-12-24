"""感測器校正：分別量測乾土與濕土，結果存入 calibration.json。"""
import statistics
import time

import config
from hardware import SensorError, SoilSensor, save_calibration


def measure(sensor, prompt):
    input(prompt)
    print("量測中，請勿移動感測器…")
    values = []
    for _ in range(10):
        values.append(sensor.read_raw())
        time.sleep(0.5)
    value = statistics.median(values)
    print(f"  原始值：{value}")
    return value


def main():
    sensor = SoilSensor()
    try:
        dry = measure(sensor, "1. 把感測器插入「乾土」，完成後按 Enter：")
        wet = measure(sensor, "2. 把感測器插入「剛澆透的濕土」，完成後按 Enter：")
    except SensorError as exc:
        print(f"校正失敗：{exc}")
        print(f"若接線無誤，可調整 config.py 的 RAW_MIN / RAW_MAX（目前 {config.RAW_MIN}~{config.RAW_MAX}）。")
        return
    finally:
        sensor.close()

    if abs(dry - wet) < 50:
        print("校正失敗：乾濕讀值太接近，請檢查感測器與接線。")
        return
    save_calibration(dry, wet)
    print("校正完成，已存入 calibration.json。請重新啟動 app.py。")


if __name__ == "__main__":
    main()
