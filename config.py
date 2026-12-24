"""系統設定：所有可調整的參數都集中在這裡。"""

# ---- 硬體腳位 ----
RELAY_PIN = 17             # 繼電器 IN 接的 GPIO（BCM 編號）
RELAY_ACTIVE_HIGH = False  # 低電位觸發的繼電器 = False；高電位觸發 = True
SPI_BUS = 0
SPI_DEVICE = 0             # CE0 = 0，CE1 = 1
SENSOR_CHANNEL = 0         # 土壤感測器接在 MCP3008 的 CH0

# ---- 感測器 ----
READ_INTERVAL = 5          # 每隔幾秒讀一次土壤濕度
SAMPLES = 15               # 每次讀取取樣幾次，再取中位數以降低雜訊
RAW_MIN = 5                # 原始值（0~1023）低於此值視為異常（斷線/短路）
RAW_MAX = 1018             # 原始值高於此值視為異常
MAX_SPREAD = 150           # 同一次取樣最大與最小值相差過多，視為接觸不良
RECOVERY_READS = 3         # 異常後要連續正常幾次，才恢復自動澆水

# ---- 澆水 ----
DRY_THRESHOLD = 35         # 濕度低於此百分比就自動澆水
AUTO_SECONDS = 3           # 自動澆水每次秒數
MANUAL_SECONDS = 3         # 手動澆水每次秒數
MAX_PUMP_SECONDS = 5       # 單次抽水絕對上限，任何情況都不會超過
SOAK_SECONDS = 60          # 澆水後等待滲透的秒數，期間不會自動澆水
MANUAL_COOLDOWN = 15       # 兩次澆水之間，手動按鈕的最短間隔秒數
MAX_AUTO_TRIES = 3         # 連續自動澆水幾次後土壤仍過乾，就鎖定自動澆水

# ---- 網頁 ----
HOST = "0.0.0.0"           # 讓同一個區域網路的手機可以連線
PORT = 5000
