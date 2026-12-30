"""感測器校正（指令版）：分別量測乾土與濕土，結果存入 calibration.json。

平常直接用網頁上的校正按鈕即可，這支程式是備用的。
"""
import statistics
import time

import config
from hardware import SensorError, SoilSensor, save_calibration


def measure(sensor, prompt):
    input(prompt)
    print("量測中，請勿移動感測器…")
    values = []
    for _ in range(config.CALIBRATION_READS):
        values.append(sensor.read_raw())
        time.sleep(0.5)
    value = statistics.median(values)
    print(f"  原始值：{value}")
    return value


def calibrate(pot):
    print(f"\n=== {pot['name']}（MCP3008 CH{pot['channel']}）===")
    sensor = SoilSensor(pot["channel"])
    try:
        dry = measure(sensor, "1. 把感測器插入「乾土」，完成後按 Enter：")
        wet = measure(sensor, "2. 把感測器插入「剛澆透的濕土」，完成後按 Enter：")
    except SensorError as exc:
        print(f"校正失敗：{exc}")
        print(f"若接線無誤，可調整 config.py 的 RAW_MIN / RAW_MAX（目前 {config.RAW_MIN}~{config.RAW_MAX}）。")
        return
    finally:
        sensor.close()

    # 我們的感測器是數值越大越乾，所以乾土的數值必須明顯較大
    if dry - wet < config.CALIBRATION_MIN_DIFF:
        print("校正失敗：乾土的數值應該明顯大於濕土，請確認乾濕順序與接線。")
        return
    save_calibration(pot["channel"], dry, wet)
    print("校正完成，已存入 calibration.json。")


def main():
    for pot in config.POTS:
        calibrate(pot)
    print("\n請重新啟動 app.py 以套用新的校正值。")


if __name__ == "__main__":
    main()
