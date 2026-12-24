"""主程式：啟動澆水控制器與 Flask 網頁。

樹莓派：python3 app.py
電腦測試（不需硬體）：python app.py --simulate
"""
import argparse
import logging
import signal
import sys

from flask import Flask, jsonify, render_template, request

import config
from controller import WateringController
from hardware import Pump, SimulatedSoil, SoilSensor, load_calibration


def create_app(controller, simulate=False):
    app = Flask(__name__)

    def reply(result):
        ok, message = result
        return jsonify(ok=ok, message=message), 200 if ok else 409

    @app.get("/")
    def index():
        return render_template("index.html", simulate=simulate)

    @app.get("/api/status")
    def status():
        return jsonify(controller.status())

    @app.post("/api/water")
    def water():
        return reply(controller.request_manual())

    @app.post("/api/stop")
    def stop():
        return reply(controller.emergency_stop())

    @app.post("/api/auto")
    def auto():
        data = request.get_json(silent=True)
        enabled = data.get("enabled") if isinstance(data, dict) else None
        if not isinstance(enabled, bool):
            return jsonify(ok=False, message="enabled 必須是 true 或 false"), 400
        return reply(controller.set_auto(enabled))

    return app


def build_controller(simulate):
    if simulate:
        # 縮短等待時間，方便展示完整流程
        config.READ_INTERVAL = 1
        config.SOAK_SECONDS = 10
        config.MANUAL_COOLDOWN = 5
        soil = SimulatedSoil()
        return WateringController(soil, Pump(relay=soil), (soil.DRY, soil.WET))
    # 先建立水泵物件，確保繼電器一開始就是關閉狀態
    pump = Pump()
    return WateringController(SoilSensor(), pump, load_calibration())


def main():
    parser = argparse.ArgumentParser(description="智慧植物自動澆水系統")
    parser.add_argument("--simulate", action="store_true", help="不使用硬體的模擬模式")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    logging.getLogger("werkzeug").setLevel(logging.WARNING)  # 隱藏每秒的網頁請求紀錄

    # 讓 kill / systemd 停止程式時也會執行 finally，把水泵關掉
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))

    controller = build_controller(args.simulate)
    controller.start()
    print(f"網頁已啟動：http://localhost:{config.PORT}（手機請改用這台機器的 IP）")
    try:
        create_app(controller, args.simulate).run(
            host=config.HOST, port=config.PORT, threaded=True)
    finally:
        controller.shutdown()


if __name__ == "__main__":
    main()
