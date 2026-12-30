"""主程式：啟動澆水控制器與 Flask 網頁。

樹莓派：python3 app.py
電腦測試（不需硬體）：python app.py --simulate
"""
import argparse
import functools
import logging
import signal
import sys
import tempfile
from pathlib import Path

from flask import Flask, Response, abort, jsonify, render_template, request, send_file

import camera as cam
import config
from controller import WateringController
from hardware import Pump, SimulatedSoil, SoilSensor, load_calibration, save_calibration


def create_app(controllers, simulate=False, camera=None):
    camera = camera or cam.Camera()
    app = Flask(__name__)

    def pot(number):
        """網址中的編號從 1 開始。"""
        if not 1 <= number <= len(controllers):
            abort(404)
        return controllers[number - 1]

    def reply(result):
        ok, message = result
        return jsonify(ok=ok, message=message), 200 if ok else 409

    def reply_all(results):
        """回傳每盆各自的結果，順序與植物相同；全部失敗才算失敗。"""
        ok = any(ok for ok, _ in results)
        return jsonify(ok=ok, messages=[text for _, text in results]), 200 if ok else 409

    @app.get("/")
    def index():
        plants = [{"name": p["name"], "has_photo": cam.photo_path(p["channel"]).exists()}
                  for p in config.POTS]
        return render_template("index.html", simulate=simulate, plants=plants,
                               has_camera=camera.available())

    @app.get("/api/status")
    def status():
        return jsonify([c.status() for c in controllers])

    @app.post("/api/pots/<int:number>/water")
    def water(number):
        return reply(pot(number).request_manual())

    @app.post("/api/water")
    def water_all():
        """每盆各澆一次；正在澆水或剛澆過的那盆會被略過。"""
        return reply_all([c.request_manual() for c in controllers])

    @app.post("/api/stop")
    def stop():
        return reply_all([c.emergency_stop() for c in controllers])

    @app.post("/api/pots/<int:number>/auto")
    def auto(number):
        controller = pot(number)
        data = request.get_json(silent=True)
        enabled = data.get("enabled") if isinstance(data, dict) else None
        if not isinstance(enabled, bool):
            return jsonify(ok=False, message="enabled 必須是 true 或 false"), 400
        return reply(controller.set_auto(enabled))

    @app.post("/api/pots/<int:number>/calibration")
    def calibration(number):
        controller = pot(number)
        actions = {
            "start": controller.start_calibration,
            "measure": controller.measure_calibration,
            "finish": controller.finish_calibration,
            "cancel": controller.cancel_calibration,
        }
        data = request.get_json(silent=True)
        action = data.get("action") if isinstance(data, dict) else None
        if not isinstance(action, str) or action not in actions:
            return jsonify(ok=False, message="action 必須是 start、measure、finish 或 cancel"), 400
        return reply(actions[action]())

    @app.get("/api/camera/frame")
    def camera_frame():
        try:
            frame = camera.frame()
        except cam.CameraError as exc:
            return jsonify(ok=False, message=str(exc)), 503
        return Response(frame, mimetype="image/jpeg", headers={"Cache-Control": "no-store"})

    @app.get("/api/pots/<int:number>/photo")
    def photo(number):
        pot(number)
        path = cam.photo_path(config.POTS[number - 1]["channel"])
        if not path.exists():
            abort(404)
        response = send_file(path, mimetype="image/jpeg")
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.post("/api/pots/<int:number>/photo")
    def save_photo(number):
        """儲存使用者在網頁上看到並選定的那一張。"""
        pot(number)
        if not request.content_length or request.content_length > config.MAX_PHOTO_BYTES:
            return jsonify(ok=False, message="照片是空的或太大"), 400
        data = request.get_data()
        if not cam.is_jpeg(data):
            return jsonify(ok=False, message="照片必須是 JPEG 格式"), 400
        try:
            cam.save_photo(config.POTS[number - 1]["channel"], data)
        except OSError as exc:
            return jsonify(ok=False, message=f"無法儲存照片：{exc}"), 500
        return jsonify(ok=True, message="照片已儲存")

    return app


def build_controllers(simulate):
    if simulate:
        # 縮短等待時間，方便展示完整流程
        config.READ_INTERVAL = 1
        config.SOAK_SECONDS = 10
        rates = config.SIM_DRY_RATES
        soils = [SimulatedSoil(rates[i % len(rates)]) for i in range(len(config.POTS))]
        return [WateringController(soil, Pump(output=soil), (soil.DRY, soil.WET), name=p["name"])
                for p, soil in zip(config.POTS, soils)]
    # 先建立所有水泵物件，確保一開始全部都是關閉狀態
    pumps = [Pump(p["pump_pin"]) for p in config.POTS]
    return [WateringController(SoilSensor(p["channel"]), pump,
                               load_calibration(p["channel"]), name=p["name"],
                               save=functools.partial(save_calibration, p["channel"]))
            for p, pump in zip(config.POTS, pumps)]


def main():
    parser = argparse.ArgumentParser(description="智慧植物自動澆水系統")
    parser.add_argument("--simulate", action="store_true", help="不使用硬體的模擬模式")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    logging.getLogger("werkzeug").setLevel(logging.WARNING)  # 隱藏每秒的網頁請求紀錄

    # 讓 kill / systemd 停止程式時也會執行 finally，把水泵關掉
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))

    controllers = build_controllers(args.simulate)
    camera = cam.SimulatedCamera() if args.simulate else cam.Camera()
    if args.simulate:  # 模擬照片放在暫存資料夾，不會蓋掉真的照片
        cam.PHOTO_DIR = Path(tempfile.mkdtemp(prefix="smart-watering-"))
    for controller in controllers:
        controller.start()
    print(f"網頁已啟動：http://localhost:{config.PORT}（手機請改用這台機器的 IP）")
    try:
        create_app(controllers, args.simulate, camera).run(
            host=config.HOST, port=config.PORT, threaded=True)
    finally:
        for controller in controllers:
            controller.emergency_stop()  # 先讓所有水泵停下，再逐一收尾
        for controller in controllers:
            controller.shutdown()
        camera.close()


if __name__ == "__main__":
    main()
