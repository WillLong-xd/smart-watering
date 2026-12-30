"""植物辨識：把照片傳給 Google Gemini 找出植物名稱，並記住使用者確認過的植物。

設定金鑰（只需一次，在樹莓派執行）：python3 plant_id.py
"""
import base64
import http.client
import itertools
import json
import logging
import os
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


class IdentifyError(Exception):
    """辨識失敗；訊息會直接顯示在網頁上。code 是 Gemini 的 HTTP 錯誤碼，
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


def load_plants():
    """回傳 {"CH0": {"name": 名稱, "scientific_name": 學名}}；檔案損壞時當作沒有資料。"""
    try:
        data = json.loads(PLANT_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        log.exception("無法讀取 %s", PLANT_FILE.name)
        return {}
    return data if isinstance(data, dict) else {}


def save_plant(channel, name, scientific_name=""):
    plants = load_plants()
    plants[f"CH{channel}"] = {"name": name, "scientific_name": scientific_name}
    write_private(PLANT_FILE, json.dumps(plants, ensure_ascii=False, indent=2))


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
        reply = generate(key, {
            "contents": [{"parts": [
                {"inline_data": {"mime_type": "image/jpeg",
                                 "data": base64.b64encode(photo).decode()}},
                {"text": prompt},
            ]}],
            "generationConfig": {
                "thinkingConfig": {"thinkingLevel": "low"},
                "responseFormat": {"text": {"mimeType": "APPLICATION_JSON", "schema": SCHEMA}},
            },
        })
        return parse_reply(reply)


def parse_reply(reply):
    """AI 的回答不一定符合格式，所以逐項檢查。"""
    try:
        parts = reply["candidates"][0]["content"]["parts"]
        result = json.loads("".join(p.get("text", "") for p in parts if not p.get("thought")))
        name = " ".join(str(result["name"]).split())[:MAX_NAME]
        confidence = result["confidence"]
        return {
            "found": result["found"] is True and bool(name),
            "name": name,
            "scientific_name": " ".join(str(result["scientific_name"]).split())[:80],
            "confidence": confidence if confidence in ("high", "medium") else "low",
        }
    except (KeyError, IndexError, TypeError, AttributeError, ValueError) as exc:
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
