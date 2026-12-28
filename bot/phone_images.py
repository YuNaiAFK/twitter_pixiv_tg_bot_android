"""Local-only writer for the phone's public image directory."""
import hashlib
import asyncio
import logging
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit

import httpx

MAX_STORAGE = 60_000_000_000
DISK_RESERVE = 2_000_000_000
_lock = threading.Lock()
_usage = None
_repair_lock = threading.Lock()
_repair_after = 0.0
logger = logging.getLogger(__name__)
FETCH_ERRORS = (OSError, ValueError, httpx.HTTPError)


def public_base():
    base = os.getenv("PHONE_IMAGE_PUBLIC_BASE", "").strip().rstrip("/")
    parsed = urlsplit(base)
    if parsed.scheme == "https" and parsed.netloc and not (parsed.username or parsed.query or parsed.fragment):
        return base
    return ""


def _suffix(data):
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return ".webp"
    raise ValueError("手機圖床不支援這種圖片格式")


def _store_one(root, name, data, stop_event):
    """Dedup and reserve bytes atomically; network requests never hold this lock."""
    import fcntl

    global _usage
    target = root / name
    with _lock, (root.parent / "phone-image-write.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if stop_event is not None and stop_event.is_set():
            return False
        if not target.is_symlink() and target.is_file():
            return True
        stamp = (root, root.stat().st_mtime_ns)
        if _usage is None or _usage[0] != stamp:
            used = sum(p.stat().st_size for p in root.iterdir()
                       if not p.name.startswith(".") and not p.is_symlink() and p.is_file())
            _usage = stamp, used
        used = _usage[1]
        if used + len(data) > MAX_STORAGE or shutil.disk_usage(root).free < len(data) + DISK_RESERVE:
            return False
        tmp = None
        try:
            with tempfile.NamedTemporaryFile(dir=root, prefix=".incoming-", delete=False) as out:
                tmp = Path(out.name)
                out.write(data)
            if stop_event is not None and stop_event.is_set():
                return False
            tmp.replace(target)
            _usage = (root, root.stat().st_mtime_ns), used + len(data)
            return True
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)


def _ready(base, *, local=False):
    try:
        if local:
            with httpx.Client(trust_env=False, timeout=2) as client:
                response = client.get(base + "/healthz")
        else:
            response = httpx.get(base + "/healthz", timeout=6)
        return response.status_code == 204 and response.headers.get("X-Phone-Image-Host") == "ready"
    except httpx.HTTPError:
        return False


def _connector_start(proc):
    try:
        if proc.stat().st_uid != os.getuid() or (proc / "comm").read_text().strip() != "cloudflared":
            return None
        if b"/tmp/phone-image-host.token" not in (proc / "cmdline").read_bytes().split(b"\0"):
            return None
        # Linux stat field 22 distinguishes a reused PID.
        return (proc / "stat").read_text().rsplit(")", 1)[1].split()[19]
    except (OSError, IndexError):
        return None


def _stop_connector(proc):
    start = _connector_start(proc)
    if start is None:
        return
    try:
        os.kill(int(proc.name), signal.SIGTERM)
        for _ in range(48):
            time.sleep(0.25)
            if _connector_start(proc) != start:
                return
        logger.warning("手機隧道舊程序 %s 未在 12 秒內退出，強制停止", proc.name)
        os.kill(int(proc.name), signal.SIGKILL)
    except ProcessLookupError:
        pass


def _restart_tunnel(project):
    for proc in Path("/proc").iterdir():
        if proc.name.isdecimal():
            _stop_connector(proc)
    # The old proot may retain its lock briefly after cloudflared exits.
    env = {**os.environ, "PHONE_TUNNEL_LOCK_WAIT": "45"}
    with (project / "data/image-tunnel.log").open("ab") as log:
        child = subprocess.Popen(["bash", str(project / "control/run-image-tunnel.sh")],
                                 stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                 start_new_session=True, env=env)
    logger.info("已啟動手機隧道啟動器（PID %s），等待公開入口恢復", child.pid)
    return child


def _on_phone():
    return os.getenv("PREFIX", "").startswith("/data/data/com.termux/")


async def watch_tunnel(base, stop):
    """Check the public route even when nobody is uploading."""
    project = Path(__file__).resolve().parent.parent
    failures = 0
    while not stop.is_set():
        try:
            if await asyncio.to_thread(_ready, base):
                failures = 0
            else:
                failures += 1
                if failures == 2:
                    failures = 0
                    await asyncio.to_thread(_recover, base, project, stop)
        except Exception:
            logger.exception("手機圖床背景檢查失敗，下輪重試")
        await asyncio.sleep(30)


def install_watchdog(app):
    previous_init, previous_shutdown = app.post_init, app.post_shutdown
    stop = threading.Event()
    task = None

    async def start(application):
        nonlocal task
        await previous_init(application)
        base = public_base()
        if base and _on_phone() and task is None:
            logger.info("手機圖床背景監測已啟動：每 30 秒檢查，連續兩次失敗自動修復")
            task = asyncio.create_task(watch_tunnel(base, stop))

    async def shutdown(application):
        stop.set()
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if previous_shutdown:
            await previous_shutdown(application)

    app.post_init, app.post_shutdown = start, shutdown


def _recover(base, project, stop_event, *, approved=False):
    global _repair_after
    if not _on_phone():
        return False
    if stop_event is not None and stop_event.is_set():
        return False
    with _repair_lock:
        if stop_event is not None and stop_event.is_set():
            return False
        if not approved and time.monotonic() < _repair_after:
            return _ready(base)
        _repair_after = time.monotonic() + 120
        logger.warning("手機圖床公開入口異常，開始修復（按鈕觸發=%s）", approved)
        try:
            if not _ready("http://127.0.0.1:8092", local=True):
                subprocess.run(["bash", str(project / "control/run-image-host.sh")],
                               stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=8)
            child = None
            if not _ready(base):
                if not (Path.home() / ".phone-image-host.token").is_file():
                    return False
                if stop_event is not None and stop_event.is_set():
                    return False
                child = _restart_tunnel(project)
            deadline = time.monotonic() + 65
            while time.monotonic() < deadline:
                if stop_event is not None and stop_event.is_set():
                    return False
                if _ready(base):
                    _repair_after = 0.0
                    logger.info("手機圖床自動修復成功")
                    return True
                if child is not None and child.poll() is not None:
                    logger.warning("手機隧道啟動器已退出（代碼 %s），請查看 image-tunnel.log",
                                   child.returncode)
                    break
                time.sleep(2)
        except (OSError, subprocess.SubprocessError):
            logger.exception("手機圖床自動修復無法完成")
        logger.warning("手機圖床修復後仍不可用")
        return False


def store_many(urls, *, fetch, stop_event=None, progress=None, workers=1, auto_repair=True):
    """Return successful image URLs keyed by position; leave remaining images to the caller."""
    base = public_base()
    if not base or not urls:
        return {}
    project = Path(__file__).resolve().parent.parent
    root = project / "data" / "public-images"
    if not _ready(base) and not (auto_repair and _recover(base, project, stop_event)):
        return {}
    result = {}
    if not root.is_dir():
        return result

    def cancelled():
        return stop_event is not None and stop_event.is_set()

    def load(source):
        if cancelled():
            return None
        try:
            data = fetch(source)
            return hashlib.sha256(data).hexdigest() + _suffix(data), data
        except FETCH_ERRORS:
            return None

    workers = min(4, max(1, workers), len(urls))
    pending = deque()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        sources = iter(urls)

        def submit():
            if not cancelled():
                try:
                    source = next(sources)
                except StopIteration:
                    return
                pending.append(pool.submit(load, source))

        for _ in range(workers):
            submit()
        i = 0
        while pending and not cancelled():
            try:
                entry = pending.popleft().result()
                if entry is not None:
                    name, data = entry
                    if not _store_one(root, name, data, stop_event):
                        break
                    result[i] = f"{base}/{name}"
                    del entry, data
            except OSError:
                pass
            finally:
                if progress is not None:
                    progress(i + 1, len(result))
            i += 1
            submit()
        for future in pending:
            future.cancel()
    return result


def _duration(seconds):
    seconds = int(seconds)
    minutes, seconds = divmod(seconds, 60)
    return f"{minutes} 分 {seconds:02d} 秒" if minutes else f"{seconds} 秒"


async def store_with_progress(urls, *, fetch, edit, stop_event=None, interval=4, workers=1, tunnel_decision=None):
    """Update the existing Telegram status, including during slow downloads or lock waits."""
    total = len(urls)
    state = (0, 0)
    started = time.monotonic()

    def report(done, stored):
        nonlocal state
        state = done, stored

    async def update(text):
        try:
            await edit(text)
        except Exception:
            logging.getLogger(__name__).debug("手機圖床進度訊息編輯失敗", exc_info=True)

    def progress_text():
        done, stored = state
        elapsed = time.monotonic() - started
        eta = (f"預估剩餘約 {_duration(max(1, round(elapsed * (total - done) / done)))}"
               if 3 <= done < total else "正在估算剩餘時間")
        filled = 10 * done // max(1, total)
        percent = 100 * done // max(1, total)
        bar = "█" * filled + "░" * (10 - filled)
        return (f"正在存入手機圖床\n已處理 {done}/{total} 張・已存 {stored} 張\n{bar} {percent}% · {done / max(0.1, elapsed):.2f} 張/s\n"
                f"已用 {_duration(elapsed)}・{eta}")

    base = public_base()
    if tunnel_decision is not None and base and urls:
        project = Path(__file__).resolve().parent.parent
        ready = await asyncio.to_thread(_ready, base)
        if not ready and _on_phone() and not (stop_event and stop_event.is_set()):
            await update("手機圖床未回應，正在自動修復並驗證隧道……")
            ready = await asyncio.to_thread(_recover, base, project, stop_event)
        while not ready and (stop_event is None or not stop_event.is_set()):
            choice = await tunnel_decision()
            if choice == "fallback":
                await update("已略過手機圖床，改用 R2／B2 備援……")
                return {}
            if choice != "retry":
                if stop_event is not None:
                    stop_event.set()
                await update("已停止，未繼續使用備援圖床。")
                return {}
            await update("正在重啟手機圖床隧道並驗證公開入口……")
            ready = await asyncio.to_thread(_recover, base, project, stop_event, approved=True)
        if not ready:
            return {}

    await update(progress_text())
    job = asyncio.create_task(asyncio.to_thread(store_many, urls, fetch=fetch,
                                                stop_event=stop_event, progress=report, workers=workers,
                                                **({"auto_repair": False} if tunnel_decision else {})))
    while not job.done():
        await asyncio.wait({job}, timeout=interval)
        if not job.done() and not (stop_event is not None and stop_event.is_set()):
            await update(progress_text())
    result = job.result()
    if stop_event is None or not stop_event.is_set():
        elapsed = _duration(time.monotonic() - started)
        remaining = total - len(result)
        detail = f"；剩餘 {remaining} 張交由備援流程處理。" if remaining else "。"
        await update(f"手機圖床已存 {len(result)}/{total} 張，用時 {elapsed}{detail}")
    return result
