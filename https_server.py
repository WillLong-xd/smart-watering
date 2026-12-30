"""另外開一個 HTTPS 網址，因為手機瀏覽器只准 HTTPS 網頁使用麥克風。

憑證由樹莓派自己產生，不是向憑證機構申請的，所以瀏覽器第一次會顯示警告。
私密金鑰 https_key.pem 只留在樹莓派，不可上傳。
"""
import logging
import os
import ssl
import subprocess
import threading
from pathlib import Path

from werkzeug.serving import ThreadedWSGIServer, WSGIRequestHandler

log = logging.getLogger(__name__)

CERT_FILE = Path(__file__).with_name("https_cert.pem")
KEY_FILE = Path(__file__).with_name("https_key.pem")


class Handler(WSGIRequestHandler):
    timeout = 30  # 連上後不說話的連線，30 秒後放棄

    def log_error(self, format, *args):
        log.debug(format, *args)  # 使用者看到憑證警告時會中斷連線，屬於正常情況


def make_certificate():
    """只在第一次產生，之後沿用；IP 改變也不必重做。"""
    if CERT_FILE.exists() and KEY_FILE.exists():
        return
    cert, key = CERT_FILE.with_suffix(".tmp"), KEY_FILE.with_suffix(".tmp")
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
         "-nodes", "-days", "3650", "-subj", "/CN=smart-watering",
         "-addext", "subjectAltName=DNS:raspberrypi.local",
         "-keyout", str(key), "-out", str(cert)],
        check=True, capture_output=True, timeout=30)
    os.chmod(key, 0o600)
    os.replace(key, KEY_FILE)
    os.replace(cert, CERT_FILE)


def start(app, host, port):
    """在背景開啟 HTTPS，成功時回傳 server；失敗時回傳 None，原本的網頁不受影響。"""
    try:
        make_certificate()
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(CERT_FILE, KEY_FILE)
        server = ThreadedWSGIServer(host, port, app, Handler)
    except (OSError, subprocess.SubprocessError, SystemExit) as exc:  # 連接埠被占用時是 SystemExit
        log.warning("無法開啟 HTTPS，網頁的語音按鈕不能使用：%s", exc)
        return None
    # 交握留給各連線自己的執行緒做，否則一支斷線的手機就會卡住所有人，包括緊急停止
    server.socket = context.wrap_socket(server.socket, server_side=True, do_handshake_on_connect=False)
    server.ssl_context = context
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server
