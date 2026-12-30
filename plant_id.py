"""植物辨識與照料建議：用 Google Gemini 從照片找出植物名稱，再依名稱提供照料建議。

設定金鑰（只需一次，在樹莓派執行）：python3 plant_id.py
"""
import base64
import http.client
import itertools
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import config

log = logging.getLogger(__name__)

KEY_FILE = Path(__file__).with_name("gemini_key.txt")
PLANT_FILE = Path(__file__).with_name("plants.json")
API = "https://generativelanguage.googleapis.com/v1beta/models"
TIMEOUT = "timeout"
MAX_NAME = 40  # 植物名稱的字數上限

PROMPT = """辨識照片中的主要植物。
name 用台灣常用的繁體中文名稱，scientific_name 用拉丁學名，無法確定到種就只寫到屬。
confidence 是你對答案的把握；看不清楚或有多種可能時不要填 high。
照片中沒有植物時，found 填 false，兩個名稱填空字串。"""

SCHEMA = {
    "type": "object",
    "properties": {
        "found": {"type": "boolean"},
        "name": {"type": "string"},
        "scientific_name": {"type": "string"},
        "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
    },
    "required": ["found", "name", "scientific_name", "confidence"],
}

CARE_PROMPT = """使用者在台灣用盆栽種植下面這種植物，請用繁體中文寫給初學者照料建議。
每一項 1 到 2 句、60 字以內，直接寫重點，不要重複植物名稱。
environment：適合的光線、溫度與濕度。
placement：建議放在家中哪裡，以及不適合的位置。
watering：大約幾天澆一次、怎麼判斷該澆水，夏天和冬天不同時要說明。
care：施肥、修剪、換盆等日常照顧。
caution：最常見的問題；對人或寵物有毒時一定要寫出來。
moisture：盆土適合的乾濕程度，只能填 dry、normal 或 moist。
dry 是要等土幾乎全乾才澆、容易爛根的植物，例如仙人掌、多肉、虎尾蘭；
moist 是土乾掉就容易受損的植物，例如蕨類；其他植物或不確定時填 normal。
moisture_reason：用一句沒有專有名詞的話，說明這種植物為什麼適合這樣澆，不要寫百分比數字。
known：這不是植物名稱，或你不認識這種植物時填 false，moisture 填 normal，其他欄位填空字串，不要編造。
植物："""

CARE_FIELDS = ("environment", "placement", "watering", "care", "caution", "moisture_reason")
CARE_SCHEMA = {
    "type": "object",
    "properties": {"known": {"type": "boolean"},
                   "moisture": {"type": "string", "enum": list(config.MOISTURE_PROFILES)},
                   **{field: {"type": "string"} for field in CARE_FIELDS}},
    "required": ["known", "moisture", *CARE_FIELDS],
}


class IdentifyError(Exception):
    """辨識或取得建議失敗；訊息會直接顯示在網頁上。code 是 Gemini 的 HTTP 錯誤碼，
    等不到回應時是 TIMEOUT，其他情況是 None。"""

    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


# ---------------- 儲存 ----------------

def write_private(path, text):
    """寫入只有自己能讀的檔案；先寫暫存檔再取代，途中斷電也不會弄壞原檔。"""
    temporary = path.with_suffix(".tmp")
    temporary.unlink(missing_ok=True)
    with open(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600),
              "w", encoding="utf-8") as file:
        file.write(text)
    os.replace(temporary, path)


_plants_lock = threading.Lock()  # 避免兩支手機同時修改時互相蓋掉


def load_plants():
    """回傳 {"CH0": {name, scientific_name, done, care, profile}}；檔案損壞時當作沒有資料。

    done 是使用者是否按過「完成設定」；care 是照料建議，profile 是確認過的澆水設定，
    還沒取得或確認時沒有這兩項。
    另有 "nicknames": {"CH0": 自訂名稱}，和植物種類分開存，重新辨識後仍會保留。
    """
    try:
        data = json.loads(PLANT_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        log.exception("無法讀取 %s", PLANT_FILE.name)
        return {}
    return data if isinstance(data, dict) else {}


def load_plant(channel):
    return load_plants().get(f"CH{channel}")


def _write_plant(channel, plant):
    plants = load_plants()
    plants[f"CH{channel}"] = plant
    write_private(PLANT_FILE, json.dumps(plants, ensure_ascii=False, indent=2))


def save_plant(channel, name, scientific_name="", done=False):
    """換了植物，舊的照料建議與澆水設定就不再適用，所以不保留。"""
    with _plants_lock:
        _write_plant(channel, {"name": name, "scientific_name": scientific_name, "done": done})


def update_plant(channel, name, **changes):
    """只在植物仍是 name 時更新，避免把建議存到剛換的另一種植物上。"""
    with _plants_lock:
        plant = load_plant(channel)
        if not plant or plant["name"] != name:
            return False
        _write_plant(channel, {**plant, **changes})
        return True


def load_nickname(channel):
    return load_plants().get("nicknames", {}).get(f"CH{channel}", "")


def save_nickname(channel, nickname):
    """空字串代表取消自訂名稱。"""
    with _plants_lock:
        plants = load_plants()
        plants["nicknames"] = {**plants.get("nicknames", {}), f"CH{channel}": nickname}
        write_private(PLANT_FILE, json.dumps(plants, ensure_ascii=False, indent=2))


def display_name(channel, default):
    """卡片標題：自訂名稱優先，其次是辨識到的植物，都沒有才用 config.py 的名稱。"""
    plant = load_plant(channel)
    return load_nickname(channel) or (plant["name"] if plant else default)


def load_profile(channel):
    profile = (load_plant(channel) or {}).get("profile")
    return profile if profile in config.MOISTURE_PROFILES else "normal"


def setup_done(channel):
    """舊版存的資料沒有 done，當時確認名稱就算完成。"""
    plant = load_plant(channel)
    return plant is not None and plant.get("done", True)


def load_key():
    try:
        return KEY_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


# ---------------- Gemini ----------------

def call_gemini(url, key, body=None):
    """呼叫 Gemini 並回傳 JSON；失敗時丟出看得懂的 IdentifyError。"""
    try:
        request = urllib.request.Request(
            url, data=None if body is None else json.dumps(body).encode(),
            headers={"x-goog-api-key": key, "Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=config.GEMINI_TIMEOUT) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")
        log.warning("Gemini 回應 %s：%s", exc.code, detail[:500])
        if "API_KEY_INVALID" in detail or exc.code in (401, 403):
            message = "Gemini 金鑰無法使用，請在樹莓派重新執行 python3 plant_id.py"
        elif exc.code == 429:
            message = "Gemini 的免費額度暫時用完了，請稍後再試"
        elif exc.code == 404:
            message = "找不到設定的 Gemini 模型，請更新 config.py 的 GEMINI_MODEL"
        elif exc.code >= 500:
            message = "Gemini 目前忙碌中，請過幾分鐘再試，或先手動輸入名稱"
        else:
            message = f"Gemini 無法處理這個要求（錯誤 {exc.code}）"
        raise IdentifyError(message, exc.code) from exc
    except (OSError, http.client.HTTPException) as exc:
        if isinstance(exc, TimeoutError) or isinstance(getattr(exc, "reason", None), TimeoutError):
            log.warning("Gemini 超過 %s 秒沒有回應：%s", config.GEMINI_TIMEOUT, exc)
            raise IdentifyError("Gemini 太久沒有回應，可能是 Google 忙碌或網路太慢。"
                                "請過幾分鐘再試，或先手動輸入名稱", TIMEOUT) from exc
        log.warning("無法連線到 Gemini：%s", exc)
        raise IdentifyError("無法連線到 Gemini，請確認樹莓派有連上網路") from exc
    except ValueError as exc:  # 金鑰含有不合法的字元，或回應不是 JSON
        raise IdentifyError("無法使用 Gemini，請重新設定金鑰後再試") from exc


def generate(key, body):
    """請模型回答。忙碌時稍後再試一次；仍不行、逾時或額度用完就改用備用模型。"""
    for model in (config.GEMINI_MODEL, config.GEMINI_BACKUP_MODEL):
        for last_try in (False, True):
            try:
                return call_gemini(f"{API}/{model}:generateContent", key, body)
            except IdentifyError as exc:
                error = exc
            busy = isinstance(error.code, int) and error.code >= 500
            if not busy and error.code not in (404, 429, TIMEOUT):
                raise error  # 金鑰錯誤或沒有網路，換模型也沒有用
            log.warning("模型 %s 沒有完成辨識，繼續嘗試", model)
            if not busy or last_try:
                break
            time.sleep(config.GEMINI_RETRY_SECONDS)
    raise error


class GeminiIdentifier:
    def available(self):
        return bool(load_key())

    def identify(self, photo, exclude=()):
        """回傳 {found, name, scientific_name, confidence}；exclude 是使用者說不對的名稱。"""
        key = load_key()
        if not key:
            raise IdentifyError("尚未設定 Gemini 金鑰，請先手動輸入植物名稱")
        prompt = PROMPT
        if exclude:
            prompt += "\n使用者確認過不是這些植物，請找其他可能：" + json.dumps(
                list(exclude), ensure_ascii=False)
        image = {"inline_data": {"mime_type": "image/jpeg",
                                 "data": base64.b64encode(photo).decode()}}
        return parse_reply(generate(key, request_body([image, {"text": prompt}], SCHEMA)))

    def care(self, name, scientific_name=""):
        """依植物名稱回傳照料建議：CARE_FIELDS 的各項文字，以及推薦的澆水設定 moisture。"""
        key = load_key()
        if not key:
            raise IdentifyError("尚未設定 Gemini 金鑰，無法取得照料建議")
        prompt = CARE_PROMPT + json.dumps([name, scientific_name], ensure_ascii=False)
        return parse_care(generate(key, request_body([{"text": prompt}], CARE_SCHEMA)))


def request_body(parts, schema):
    return {
        "contents": [{"parts": parts}],
        "generationConfig": {
            "thinkingConfig": {"thinkingLevel": "low"},
            "responseFormat": {"text": {"mimeType": "APPLICATION_JSON", "schema": schema}},
        },
    }


BAD_REPLY = (KeyError, IndexError, TypeError, AttributeError, ValueError)


def answer_json(reply):
    parts = reply["candidates"][0]["content"]["parts"]
    return json.loads("".join(p.get("text", "") for p in parts if not p.get("thought")))


def parse_care(reply):
    try:
        result = answer_json(reply)
        known = result["known"] is True
        moisture = result["moisture"]
        care = {field: " ".join(str(result[field]).split())[:300] for field in CARE_FIELDS}
    except BAD_REPLY as exc:
        log.warning("看不懂 Gemini 的回答：%.500s", reply)
        raise IdentifyError("這次沒有得到照料建議，請再試一次") from exc
    if not known or not all(care.values()):
        raise IdentifyError("AI 不認識這個植物名稱，請確認有沒有打錯字")
    return {**care, "moisture": moisture if moisture in config.MOISTURE_PROFILES else "normal"}


def parse_reply(reply):
    """AI 的回答不一定符合格式，所以逐項檢查。"""
    try:
        result = answer_json(reply)
        name = " ".join(str(result["name"]).split())[:MAX_NAME]
        confidence = result["confidence"]
        return {
            "found": result["found"] is True and bool(name),
            "name": name,
            "scientific_name": " ".join(str(result["scientific_name"]).split())[:80],
            "confidence": confidence if confidence in ("high", "medium") else "low",
        }
    except BAD_REPLY as exc:
        log.warning("看不懂 Gemini 的回答：%.500s", reply)
        raise IdentifyError("這次沒有得到辨識結果，請再試一次或重拍照片") from exc


class SimulatedIdentifier:
    """模擬模式：不連網路，輪流回答幾種植物。"""

    def __init__(self):
        self._answers = itertools.cycle([
            ("橡皮樹", "Ficus elastica", "medium"),
            ("琴葉榕", "Ficus lyrata", "low"),
        ])

    def available(self):
        return True

    def identify(self, photo, exclude=()):
        name, scientific_name, confidence = next(self._answers)
        return {"found": True, "name": name, "scientific_name": scientific_name,
                "confidence": confidence}

    def care(self, name, scientific_name=""):
        return {
            "environment": "喜歡明亮的散射光，適合 18 到 30 度，濕度中等即可。",
            "placement": "放在靠窗但不會被太陽直射的位置，避免冷氣直吹。",
            "watering": "夏天約 5 到 7 天澆一次，冬天約 10 到 14 天；表土乾了再澆。",
            "care": "春夏每月施一次稀釋液肥，每 1 到 2 年換盆。",
            "caution": "澆水過多容易爛根；汁液可能刺激皮膚，避免寵物啃咬。",
            "moisture": "dry",
            "moisture_reason": "它的葉子能存水，土一直濕著反而容易爛根。",
        }


def main():
    print("到 https://aistudio.google.com/api-keys 複製金鑰，貼在這裡再按 Enter。")
    key = input("金鑰：").strip()
    if not key:
        print("沒有輸入金鑰，設定沒有變更。")
        return
    try:
        call_gemini(f"{API}/{config.GEMINI_MODEL}", key)  # 只查詢模型資料，不耗用辨識額度
    except IdentifyError as exc:
        print(f"金鑰沒有儲存：{exc}")
        return
    write_private(KEY_FILE, key + "\n")
    print("金鑰可以使用，已儲存。重新整理網頁就能辨識植物，不必重新啟動程式。")


if __name__ == "__main__":
    main()
