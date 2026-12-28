"""Keep the Termux loopback control panel available independently of Telegram."""
import http.client
import logging
import os
from pathlib import Path
import subprocess
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
LOG = logging.getLogger(__name__)


def ready(port):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        conn.request("GET", "/manifest.webmanifest")
        return conn.getresponse().status == 200
    except (OSError, http.client.HTTPException):
        return False
    finally:
        conn.close()


def watch(port):
    failures = 0
    previous = None
    while True:
        try:
            pid = (ROOT / "data/panel.pid").read_text().strip()
        except OSError:
            pid = ""
        if (ROOT / "data/panel.paused").exists() or ready(port):
            failures = 0
        else:
            failures = failures + 1 if failures and previous == pid else 1
            previous = pid
        if failures >= 2:
            failures = 0
            LOG.warning("控制台連續兩次無回應，嘗試恢復")
            try:
                subprocess.run(["bash", str(ROOT / "control/run-panel.sh"), "recover", pid],
                               cwd=ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=15, check=True)
                if ready(port):
                    LOG.info("控制台已恢復")
                    continue
            except (OSError, subprocess.SubprocessError):
                LOG.exception("控制台啟動失敗")
            LOG.warning("控制台仍無回應，60 秒後重新檢查")
            time.sleep(60)
            continue
        time.sleep(15)


def start():
    if not os.getenv("PREFIX", "").startswith("/data/data/com.termux/"):
        return
    if os.getenv("PANEL_HOST") not in (None, "", "localhost", "127.0.0.1"):
        return
    try:
        port = int(os.getenv("PANEL_PORT") or 8090)
        if not 1 <= port <= 65535:
            raise ValueError
    except ValueError:
        LOG.warning("控制台連接埠設定無效，未啟動監測")
        return
    threading.Thread(target=watch, args=(port,), daemon=True, name="panel-watch").start()
    LOG.info("控制台背景監測已啟動：每 15 秒檢查一次")
