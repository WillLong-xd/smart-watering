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
import https_server
import plant_id
import voice
from controller import WateringController
from hardware import Pump, SimulatedSoil, SoilSensor, load_calibration, save_calibration


def pot_name(pot):
    return plant_id.display_name(pot["channel"], pot["name"])


def create_app(controllers, simulate=False, camera=None, identifier=None):
    camera = camera or cam.Camera()
    identifier = identifier or plant_id.GeminiIdentifier()
    app = Flask(__name__)
    app.config["HTTPS_PORT"] = None  # HTTPS 開啟成功後由 main() 填入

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
        species = plant_id.load_plants()
        plants = [{"name": pot_name(p), "nickname": plant_id.load_nickname(p["channel"]),
                   "has_photo": cam.photo_path(p["channel"]).exists(),
                   "species": species.get(f"CH{p['channel']}")} for p in config.POTS]
        return render_template("index.html", simulate=simulate, plants=plants,
                               has_camera=camera.available(),
                               can_identify=identifier.available(),
                               max_name=plant_id.MAX_NAME, max_ask=voice.MAX_TEXT,
                               max_tries=config.MAX_AUTO_TRIES,
                               https_port=app.config["HTTPS_PORT"],
                               species=[p["species"] for p in plants],
                               profiles=config.MOISTURE_PROFILES,
                               cares=[(p["species"] or {}).get("care") for p in plants])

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

    @app.post("/api/transcribe")
    def transcribe():
        """手機不能自己辨識語音時，把錄音轉成文字；只回傳文字，不會執行指令，也不儲存錄音。"""
        if not request.content_length or request.content_length > config.MAX_AUDIO_BYTES:
            return jsonify(ok=False, message="錄音是空的或太長"), 400
        audio = request.get_data()
        if audio[:4] != b"RIFF" or audio[8:12] != b"WAVE":
            return jsonify(ok=False, message="錄音必須是 WAV 格式"), 400
        try:
            text = identifier.transcribe(audio)
        except plant_id.IdentifyError as exc:
            return jsonify(ok=False, message=str(exc)), 503
        if not text:
            return jsonify(ok=False, message="沒有聽清楚，請靠近手機再說一次"), 422
        return jsonify(ok=True, text=text[:voice.MAX_TEXT])

    @app.post("/api/pots/<int:number>/ask")
    def ask(number):
        """處理說出或輸入的一句話；停止、澆水與查濕度不需要網路。"""
        controller = pot(number)
        data = request.get_json(silent=True)
        text = data.get("text") if isinstance(data, dict) else None
        if not isinstance(text, str) or not text.strip() or len(text) > voice.MAX_TEXT:
            return jsonify(ok=False, message=f"請說 1 到 {voice.MAX_TEXT} 個字"), 400
        status = controller.status()
        pumping = any(c.status()["pumping"] for c in controllers)
        # 先只用記憶體裡的名稱判斷是不是停止，不讀檔案
        if voice.understand(text, [status["name"]], pumping) == "stop":
            for c in controllers:
                c.emergency_stop()
            return jsonify(ok=True, message="水泵已停止，自動澆水也關閉了。要恢復請按自動澆水旁邊的「開啟」。")

        plant = plant_id.load_plant(config.POTS[number - 1]["channel"])
        names = [status["name"], *([plant["name"]] if plant else [])]
        intent = voice.understand(text, names, pumping)
        if intent == "water":
            return reply(controller.request_manual())  # 和「手動澆水一次」相同，遵守所有限制
        if intent == "status":
            return jsonify(ok=True, message=voice.describe(status))
        if intent in ("auto", "unclear"):
            return reply((False, voice.AUTO_HELP if intent == "auto" else voice.HELP))

        advice = (plant or {}).get("care")
        answer = voice.saved_answer(text, advice)
        if answer:
            return jsonify(ok=True, message=answer)
        try:
            return jsonify(ok=True, message=identifier.answer(text, plant, voice.describe(status)))
        except plant_id.IdentifyError as exc:
            answer = voice.saved_answer(text, advice, related=True)
            if answer:
                return jsonify(ok=True, message=f"AI 現在沒有回應，先用之前的照料建議回答：{answer}")
            return jsonify(ok=False, message=str(exc)), 503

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

    @app.post("/api/pots/<int:number>/identify")
    def identify(number):
        """辨識已儲存的照片；只回傳結果，等使用者確認後才儲存。"""
        pot(number)
        data = request.get_json(silent=True)
        exclude = data.get("exclude", []) if isinstance(data, dict) else None
        if (not isinstance(exclude, list) or len(exclude) > 10
                or not all(isinstance(n, str) and len(n) <= plant_id.MAX_NAME for n in exclude)):
            return jsonify(ok=False, message="exclude 必須是植物名稱的清單"), 400
        path = cam.photo_path(config.POTS[number - 1]["channel"])
        if not path.exists():
            return jsonify(ok=False, message="還沒有照片，請先拍攝植物"), 409
        try:
            return jsonify(ok=True, **identifier.identify(path.read_bytes(), exclude))
        except plant_id.IdentifyError as exc:
            return jsonify(ok=False, message=str(exc)), 503

    @app.post("/api/pots/<int:number>/plant")
    def save_plant(number):
        """儲存使用者確認或手動輸入的植物。"""
        controller = pot(number)
        data = request.get_json(silent=True)
        data = data if isinstance(data, dict) else {}
        name, scientific = data.get("name"), data.get("scientific_name", "")
        if not isinstance(name, str) or not isinstance(scientific, str):
            return jsonify(ok=False, message="請輸入植物名稱"), 400
        name, scientific = " ".join(name.split()), " ".join(scientific.split())
        if not 1 <= len(name) <= plant_id.MAX_NAME or len(scientific) > 80:
            return jsonify(ok=False, message=f"植物名稱必須是 1 到 {plant_id.MAX_NAME} 個字"), 400
        try:
            # 已經設定完成過的，換植物時不必再等一次
            plant_id.save_plant(config.POTS[number - 1]["channel"], name, scientific,
                                done=not controller.status()["waiting"])
        except OSError as exc:
            return jsonify(ok=False, message=f"無法儲存植物名稱：{exc}"), 500
        controller.rename(pot_name(config.POTS[number - 1]))
        controller.set_limits(config.MOISTURE_PROFILES["normal"])  # 換了植物，等使用者確認新的澆水設定
        return jsonify(ok=True, message=f"已設定為{name}", name=name, scientific_name=scientific)

    @app.post("/api/pots/<int:number>/name")
    def rename(number):
        """修改卡片上顯示的名稱；空白代表改回植物名稱。不影響植物種類與照料建議。"""
        controller = pot(number)
        data = request.get_json(silent=True)
        nickname = data.get("name") if isinstance(data, dict) else None
        nickname = " ".join(nickname.split()) if isinstance(nickname, str) else None
        if nickname is None or len(nickname) > plant_id.MAX_NAME:
            return jsonify(ok=False, message=f"名稱最多 {plant_id.MAX_NAME} 個字"), 400
        try:
            plant_id.save_nickname(config.POTS[number - 1]["channel"], nickname)
        except OSError as exc:
            return jsonify(ok=False, message=f"無法儲存名稱：{exc}"), 500
        name = pot_name(config.POTS[number - 1])
        controller.rename(name)
        return jsonify(ok=True, message=f"名稱已改為{name}", nickname=nickname)

    @app.post("/api/pots/<int:number>/care")
    def care(number):
        """取得目前植物的照料建議並儲存。"""
        pot(number)
        channel = config.POTS[number - 1]["channel"]
        plant = plant_id.load_plant(channel)
        if not plant:
            return jsonify(ok=False, message="請先辨識植物或輸入植物名稱"), 409
        try:
            advice = identifier.care(plant["name"], plant["scientific_name"])
            if not plant_id.update_plant(channel, plant["name"], care=advice):
                return jsonify(ok=False, message="植物剛剛換了，請重新取得建議"), 409
        except plant_id.IdentifyError as exc:
            return jsonify(ok=False, message=str(exc)), 503
        except OSError as exc:
            return jsonify(ok=False, message=f"無法儲存照料建議：{exc}"), 500
        return jsonify(ok=True, care=advice)

    @app.post("/api/pots/<int:number>/finish")
    def finish(number):
        """套用使用者確認的澆水設定；第一次設定時，自動澆水從這時開始。"""
        controller = pot(number)
        data = request.get_json(silent=True)
        profile = data.get("profile") if isinstance(data, dict) else None
        channel = config.POTS[number - 1]["channel"]
        plant = plant_id.load_plant(channel)
        # 數字由這裡從儲存的建議取出，網頁只傳選了哪一種
        limits = plant_id.choose_limits(plant, profile) if isinstance(profile, str) else None
        if plant and not limits:
            return jsonify(ok=False, message="請選擇一種澆水設定"), 400
        try:
            if not plant or not plant_id.update_plant(channel, plant["name"], done=True, profile=profile,
                                                      limits=limits):
                return jsonify(ok=False, message="請先辨識植物或輸入植物名稱"), 409
        except OSError as exc:
            return jsonify(ok=False, message=f"無法儲存設定：{exc}"), 500
        controller.set_limits(limits)
        controller.finish_setup()
        auto = controller.status()["auto"]
        return jsonify(ok=True, message="設定完成，自動澆水目前為" + ("開啟" if auto else "關閉"))

    return app


def setup_options(channel):
    """使用者按下「完成設定」或選擇略過之前，自動澆水要先等待。"""
    done = cam.skip_path(channel).exists() or plant_id.setup_done(channel)
    return {"waiting": not done, "limits": plant_id.load_limits(channel),
            "skip_setup": functools.partial(cam.skip_setup, channel)}


def build_controllers(simulate):
    if simulate:
        # 縮短等待時間，方便展示完整流程
        config.READ_INTERVAL = 1
        config.SOAK_SECONDS = 10
        rates = config.SIM_DRY_RATES
        soils = [SimulatedSoil(rates[i % len(rates)]) for i in range(len(config.POTS))]
        return [WateringController(soil, Pump(output=soil), (soil.DRY, soil.WET), name=pot_name(p),
                                   **setup_options(p["channel"]))
                for p, soil in zip(config.POTS, soils)]
    # 先建立所有水泵物件，確保一開始全部都是關閉狀態
    pumps = [Pump(p["pump_pin"]) for p in config.POTS]
    return [WateringController(SoilSensor(p["channel"]), pump,
                               load_calibration(p["channel"]), name=pot_name(p),
                               save=functools.partial(save_calibration, p["channel"]),
                               **setup_options(p["channel"]))
            for p, pump in zip(config.POTS, pumps)]


def main():
    parser = argparse.ArgumentParser(description="智慧植物自動澆水系統")
    parser.add_argument("--simulate", action="store_true", help="不使用硬體的模擬模式")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    logging.getLogger("werkzeug").setLevel(logging.WARNING)  # 隱藏每秒的網頁請求紀錄

    # 讓 kill / systemd 停止程式時也會執行 finally，把水泵關掉
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))

    if args.simulate:  # 模擬資料放在暫存資料夾，不會蓋掉真的照片與植物
        cam.PHOTO_DIR = Path(tempfile.mkdtemp(prefix="smart-watering-"))
        plant_id.PLANT_FILE = cam.PHOTO_DIR / "plants.json"
    controllers = build_controllers(args.simulate)
    camera = cam.SimulatedCamera() if args.simulate else cam.Camera()
    identifier = plant_id.SimulatedIdentifier() if args.simulate else plant_id.GeminiIdentifier()
    for controller in controllers:
        controller.start()
    app = create_app(controllers, args.simulate, camera, identifier)
    print(f"網頁已啟動：http://localhost:{config.PORT}（手機請改用這台機器的 IP）")
    try:
        if https_server.start(app, config.HOST, config.HTTPS_PORT):
            app.config["HTTPS_PORT"] = config.HTTPS_PORT
            print(f"語音按鈕用的網頁：https://localhost:{config.HTTPS_PORT}（按網頁上的「按一下說話」會自動前往）")
        app.run(host=config.HOST, port=config.PORT, threaded=True)
    finally:
        for controller in controllers:
            controller.emergency_stop()  # 先讓所有水泵停下，再逐一收尾
        for controller in controllers:
            controller.shutdown()
        camera.close()


if __name__ == "__main__":
    main()
