"""聽懂網頁「用說的」輸入框的文字：停止、澆水、查濕度都在這裡判斷，不需要網路。

安全原則：
- 停止最優先，寧可多停一次，也不要漏掉。
- 只有整句都是澆水指令才會澆水；只要像問句或聽不懂，就不澆。
- 其他問題才交給 Gemini，而且它的回答只會顯示與唸出來，不能操作水泵。
"""
import re

MAX_TEXT = 200  # 一次最多幾個字

HELP = "我沒有澆水。要澆水請說「幫我澆水」，要停止請說「停止澆水」。"
AUTO_HELP = "我沒有更改設定。要開啟自動澆水，請按卡片上「自動澆水」旁邊的按鈕。"

NOT_STOP = re.compile("(?:不要|別|不用|不必)停")
STOP = re.compile("停(?!滯|車|止?生長|止?長|止?開花)|stop"
                  "|關(?:掉|閉|上)?(?:自動|澆|水|抽|泵|馬達|幫浦)|(?:水|泵|馬達|幫浦).?關|^關掉$"
                  "|(?:(?<!要)不要|別|(?<!用)不用)再?澆(?!太)", re.I)
QUESTION = re.compile("嗎|呢|什麼|甚麼|為何|怎|如何|何時|多久|多少|幾|哪|是否|如果|應該"
                      "|(要|會|是|能|該|用)不\\1|可不可|需不需|有沒有|好不好")
# 語氣上是問句，其實是請求：「可以停止澆水嗎」「停止澆水好嗎」
POLITE_STOP = re.compile("^(?:你|請|麻煩)*(?:可以|能|可不可以|能不能)(?!不).*停|(?:好嗎|好不好|可以嗎)$")

SUBJECT = "我的|這株|這盆|這棵|植物|盆栽|花|它"
WATER = "澆(?:一下|一次|一點|點|個|些)?(?:水|花)|澆一下"
ENDING = "(?:一次|一下|吧|啦|喔|哦|謝謝|感謝)*"


def normalize(text):
    """去掉空白與標點；結尾的問號改成「嗎」，才不會把問句當成指令。"""
    asked = re.search(r"[?？]\s*$", text)
    text = re.sub(r"[\W_]+", "", text)
    return text + "嗎" if asked and not QUESTION.search(text) else text


def is_stop(text):
    """像「為什麼停止澆水」這種問句不算，否則只是發問就會關掉自動澆水。"""
    if NOT_STOP.search(text) or not STOP.search(text):
        return False
    return not QUESTION.search(text) or bool(POLITE_STOP.search(text))


def is_water(text, names):
    subject = "(?:" + "|".join([SUBJECT, *(re.escape(normalize(n)) for n in names if normalize(n))]) + ")+"
    to_plant = f"(?:(?:幫忙|幫我?|替|給|把)(?:{subject})?)"
    command = (f"(?:{subject}(?=幫|請|麻煩))?"
               f"(?:請你?|麻煩你?|拜託你?|現在|馬上|立刻|趕快|快點?|我想?要|我想|開始|手動|先|再|{to_plant})*"
               f"(?:{WATER}){ENDING}")
    # 帶有「嗎」的句子，要明確說「幫我」才算請求；「可以澆水嗎」只是發問
    please = f"(?:請|麻煩|你)*(?:幫忙|幫我)(?:{to_plant})?(?:{WATER}){ENDING}"
    request = f"你?(?:可以|可不可以|能|能不能){please}嗎?|{please}(?:好嗎|可以嗎|好不好)"
    return bool(re.fullmatch(f"{command}|{request}", text))


def is_status(text, names):
    subject = "|".join([SUBJECT, "現在|目前|今天|土壤|土", *(re.escape(normalize(n)) for n in names if normalize(n))])
    if re.fullmatch(f"(?:{subject}|的)*(?:需要|需不需要|要|要不要|該|該不該|可以|可不可以|能|能不能)澆水了?[嗎呢]?", text):
        return True
    if re.fullmatch(f"(?:{subject}|的)*(?:會不會|會|是不是|有沒有|有)?(?:太|很|多)?(?:乾|濕|溼)(?:不乾|不濕|不溼)?了?[嗎呢]?", text):
        return True
    return bool(re.search("濕度|溼度", text)) and not re.search(
        "適合|喜歡|空氣|環境|應該|理想|最好|需要|要多|設定|上限|下限|為什麼|怎|如何|什麼", text)


def understand(text, names=(), pumping=False):
    """回傳 "stop"、"water"、"status"、"question"、"auto" 或 "unclear"。

    names 是目前這盆植物的名稱，讓「幫黃金葛澆水」也聽得懂。
    """
    text = normalize(text)
    if pumping and STOP.search(text) and not NOT_STOP.search(text):
        return "stop"  # 正在抽水時不管是不是問句，例如「怎麼還不停」
    if is_stop(text):
        return "stop"
    if is_water(text, names):
        return "water"
    if is_status(text, names):
        return "status"
    if QUESTION.search(text):
        return "question"
    if re.search("(?:開|恢復|啟).*自動", text):
        return "auto"
    if not text or "澆" in text or NOT_STOP.search(text):
        return "unclear"
    return "question"


def describe(s):
    """把控制器的狀態說成一句話。"""
    if s["calibration"]:
        return "感測器校正中，暫時不知道濕度。"
    if not s["calibrated"]:
        return "感測器還沒校正，不知道濕度。請先按「校正感測器」。"
    if s["error"] or s["moisture"] is None:
        return f"現在沒有可靠的濕度。{s['error'] or '尚未取得讀值'}。"
    text = f"目前濕度 {s['moisture']:g}%，"
    if s["pumping"]:
        return text + "正在澆水。"
    if s["too_wet"]:
        return text + "已經夠濕了，不能再澆水。"
    if s["moisture"] >= s["threshold"]:
        return text + "不需要澆水。"
    text += "土壤太乾。"
    if s["locked"]:
        return text + "自動澆水已鎖定，請檢查水箱、水管與感測器。"
    if s["soak_remaining"]:
        return text + "剛澆過水，正在等水滲透。"
    if not s["auto"]:
        return text + "自動澆水是關閉的，要澆水請說「幫我澆水」。"
    if s["waiting"]:
        return text + "植物設定還沒完成，所以不會自動澆水。要澆水請說「幫我澆水」。"
    return text + "系統會自動澆水。"


# 常見的問題直接用已經儲存的照料建議回答，不必等 Gemini
QUICK = {
    "placement": "(?:放|擺).*(?:哪|什麼地方|什麼位置)",
    "watering": "(?:多久|幾天|什麼時候|何時).*澆",
}
# Gemini 沒有回應時，改用最接近的一項建議
RELATED = {
    "caution": "毒|貓|狗|寵物|小孩|注意|黃|爛|枯|蟲",
    "watering": "澆|水",
    "placement": "放|擺|位置|室內|室外|窗|陽台",
    "environment": "光|太陽|曬|溫度|冷|熱|濕|溼|環境",
    "care": "肥|剪|換盆|照顧|養",
}


def saved_answer(text, care, related=False):
    """從儲存的照料建議找答案，找不到就回傳 None。"""
    text = normalize(text)
    if not care or (not related and len(text) > 14):
        return None  # 句子較長，通常有特別的條件，交給 Gemini 比較準
    for field, pattern in (RELATED if related else QUICK).items():
        if re.search(pattern, text) and care.get(field):
            return care[field]
    return None
