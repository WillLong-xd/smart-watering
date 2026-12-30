"""到維基百科查植物條目，當作 AI 訂濕度上下限的參考資料（免費，不需要金鑰）。"""
import http.client
import json
import logging
import re
import urllib.parse
import urllib.request

import config

log = logging.getLogger(__name__)

# 和種植有關的章節；其他章節（分類、文化、化學成分等）略過，減少傳給 AI 的文字
USEFUL = re.compile("栽培|栽種|種植|种植|養護|养护|照顧|照料|繁殖|生長|生长|習性|习性|生態|生态|分布|分佈|環境|环境"
                    "|cultivat|grow|care|habitat|ecolog|distribut|propagat|garden", re.I)
MAX_TEXT = 4000  # 每個條目最多取幾個字


def fetch_article(language, title):
    """回傳 {title, url, text}；找不到、是消歧義頁或連不上時回傳 None。"""
    query = urllib.parse.urlencode({
        "action": "query", "format": "json", "formatversion": 2, "redirects": 1,
        "prop": "extracts|info|pageprops", "inprop": "url", "ppprop": "disambiguation",
        "explaintext": 1, "titles": title.replace("|", " "),
    })
    request = urllib.request.Request(f"https://{language}.wikipedia.org/w/api.php?{query}",
                                     headers={"User-Agent": "smart-watering/1.0 (student project)"})
    try:
        with urllib.request.urlopen(request, timeout=config.WIKI_TIMEOUT) as response:
            page = json.load(response)["query"]["pages"][0]
        if page.get("missing") or page.get("invalid") or "pageprops" in page:
            return None
        text = useful_text(page["extract"])
        url = page["fullurl"]
        if not text or not url.startswith("https://"):
            return None
        return {"title": page["title"], "url": url, "text": text}
    except (OSError, http.client.HTTPException, ValueError, KeyError, IndexError, TypeError) as exc:
        log.warning("查不到維基百科「%s」：%s", title, exc)
        return None


def useful_text(extract):
    """保留開頭簡介，以及和種植有關的章節。"""
    parts = re.split(r"^(==[^=].*?==)\s*$", extract, flags=re.M)
    kept = [parts[0].strip()[:1200]]
    kept += [f"{heading}\n{body.strip()}" for heading, body in zip(parts[1::2], parts[2::2])
             if USEFUL.search(heading) and body.strip()]
    return "\n".join(kept).strip()[:MAX_TEXT]


def find_articles(name, scientific_name=""):
    """中文條目先用學名找（較不會找錯），找不到再用中文名；另外用學名找內容較完整的英文條目。"""
    chinese = (scientific_name and fetch_article("zh", scientific_name)) or fetch_article("zh", name)
    english = fetch_article("en", scientific_name) if scientific_name else None
    return [article for article in (chinese, english) if article]
