"""系統設定：所有可調整的參數都集中在這裡。"""

# ---- 硬體腳位 ----
# 每盆植物一組：channel = MCP3008 通道，pump_pin = 水泵模組 TRIG 的 GPIO（BCM 編號）
# 目前只用一個水泵。要加接第二組時，把「植物 2」那行最前面的 # 刪掉即可啟用。
POTS = [
    {"name": "植物 1", "channel": 0, "pump_pin": 17},    # CH0，實體腳位 11
    # {"name": "植物 2", "channel": 1, "pump_pin": 27},    # CH1，實體腳位 13
]
PUMP_ACTIVE_HIGH = True    # HW-517：High = 水泵開，Low = 水泵關
SPI_BUS = 0
SPI_DEVICE = 0             # CE0 = 0，CE1 = 1

# ---- 感測器 ----
READ_INTERVAL = 5          # 每隔幾秒讀一次土壤濕度
SAMPLES = 15               # 每次讀取取樣幾次，再取中位數以降低雜訊
RAW_MIN = 5                # 原始值（0~1023）低於此值視為異常（斷線/短路）
RAW_MAX = 1018             # 原始值高於此值視為異常
MAX_SPREAD = 150           # 同一次取樣最大與最小值相差過多，視為接觸不良
RECOVERY_READS = 3         # 異常後要連續正常幾次，才恢復自動澆水

# ---- 校正 ----
CALIBRATION_READS = 10     # 乾土、濕土各量幾次（約每 0.5 秒一次），再取中位數
CALIBRATION_MIN_DIFF = 50  # 乾土原始值至少要比濕土大這麼多，否則視為校正失敗

# ---- 澆水 ----
DRY_THRESHOLD = 35         # 濕度低於此百分比就自動澆水
WET_LIMIT = 85             # 濕度達到此百分比就不能再澆水（手動也不行）
# 澆水設定：(低於多少 % 自動澆水, 到多少 % 就不能再澆)。% 是校正後的相對濕度，乾土 0、濕土 100。
# 平常由 AI 依植物訂出數字；沒有 AI 的建議時，使用者可以從下面三種選一種。
MOISTURE_PROFILES = {
    "dry": (20, 60),       # 偏乾：仙人掌、多肉、虎尾蘭等怕爛根的植物
    "normal": (DRY_THRESHOLD, WET_LIMIT),
    "moist": (50, 90),     # 偏濕：蕨類等不耐乾的植物
}
# AI 訂的數字一定會被限制在這些範圍內
AI_LOW_RANGE = (10, 55)    # 「低於多少就澆水」的範圍
AI_HIGH_RANGE = (50, 90)   # 「到多少就不再澆」的範圍
AI_MIN_GAP = 25            # 兩個數字至少相差多少，太近會澆一次就停、停了又澆
AUTO_SECONDS = 3           # 自動澆水每次秒數
MANUAL_SECONDS = 3         # 手動澆水每次秒數
MAX_PUMP_SECONDS = 5       # 單次抽水絕對上限，任何情況都不會超過
SOAK_SECONDS = 60          # 澆水後等待滲透的秒數，期間自動與手動都不能澆水
MAX_AUTO_TRIES = 3         # 連續自動澆水幾次後土壤仍過乾，就鎖定自動澆水

# ---- 攝影機 ----
CAMERA_WIDTH = 1280
CAMERA_HEIGHT = 720
CAMERA_FPS = 10
CAMERA_TIMEOUT = 8         # 幾秒內沒有新畫面就視為攝影機異常
CAMERA_IDLE_SECONDS = 5    # 沒有人看畫面幾秒後關閉攝影機
MAX_PHOTO_BYTES = 5_000_000  # 單張照片的大小上限

# ---- 語音輸入 ----
MAX_AUDIO_BYTES = 1_000_000  # 手機錄音的大小上限；網頁最多錄 10 秒，約 320 KB

# ---- 植物辨識 ----
# gemini-3.8-flash 的免費版常常忙碌或等不到回應，所以用反應快的 Flash-Lite
GEMINI_MODEL = "gemini-3.5-flash-lite"
GEMINI_BACKUP_MODEL = "gemini-3.1-flash-lite"  # 主要模型忙碌、逾時或額度用完時改用
GEMINI_RETRY_SECONDS = 3   # 模型忙碌時，等幾秒再試
GEMINI_TIMEOUT = 25        # 每個模型最多等幾秒，逾時就換備用模型
WIKI_TIMEOUT = 8           # 查維基百科每個條目最多等幾秒

# ---- 模擬模式（--simulate）----
# 每盆土每秒下降的濕度（%），依 POTS 的順序；只影響模擬，不影響真實硬體
SIM_DRY_RATES = [0.6, 1.2]

# ---- 網頁 ----
HOST = "0.0.0.0"           # 讓同一個區域網路的手機可以連線
PORT = 5000
HTTPS_PORT = 5443          # 語音按鈕用的網址：https://<樹莓派IP>:5443
