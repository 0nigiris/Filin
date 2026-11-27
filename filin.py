#!/usr/bin/env python3
"""Филин: первое же физическое касание мыши или клавиатуры — фото с вебкамеры и замок экрана.
Linux и Windows.

Зачем: он уходит, оставив экран включённым (чтобы ассистент видел экран), а дверь в комнату
открыта. Запирать заранее нельзя — ассистент потеряет снимки экрана; значит, запирать в тот миг,
когда кто-то тронет компьютер, и запомнить его лицо.

Слушаются только устройства с физическим USB-адресом (phys начинается с «usb-»): виртуальные
(ydotool, gsr-ui) нажимают сами программы, и от них замок срабатывал бы впустую. Хватает прав
пользователя: logind выдаёт ACL на клавиатуру и мышь сидящему за местом. Срабатывает один раз
и выходит — когда он вернётся и отопрёт экран, Филин уже не мешает.

    filin [--delay СЕК]          по умолчанию 15 с, чтобы успеть отойти
    systemd-run --user --unit=filin filin     в фоне; снять: systemctl --user stop filin
"""

import argparse
import getpass
import glob
import os
import select
import struct
import subprocess
import time
from datetime import datetime
from pathlib import Path

EVENT = struct.Struct("llHHi")  # struct input_event на 64-битной машине
TOUCH = {1, 2, 3}  # EV_KEY, EV_REL, EV_ABS; EV_SYN и EV_MSC шлёт и сама клавиатура
WINDOWS = os.name == "nt"


def _pictures() -> Path:
    try:
        got = "" if WINDOWS else subprocess.run(["xdg-user-dir", "PICTURES"], capture_output=True, text=True).stdout
    except OSError:
        got = ""
    # ponytail: на Windows «Изображения» бывают перенесены в OneDrive; тогда — SHGetKnownFolderPath.
    return Path(got.strip() or Path.home() / "Pictures") / "Филин"


OUT = _pictures()


def devices() -> dict[int, str]:
    fds = {}
    for path in sorted(glob.glob("/dev/input/event*")):
        sys_dir = f"/sys/class/input/{os.path.basename(path)}/device"
        try:
            phys = Path(sys_dir, "phys").read_text().strip()
            name = Path(sys_dir, "name").read_text().strip()
            if phys.startswith("usb-"):
                fds[os.open(path, os.O_RDONLY | os.O_NONBLOCK)] = name
        except OSError:
            pass  # нет прав (планшет, кнопки корпуса) — не наше
    return fds


def seat_session() -> str:
    for line in subprocess.run(["loginctl", "list-sessions", "--no-legend"],
                               capture_output=True, text=True).stdout.splitlines():
        cols = line.split()
        if len(cols) > 3 and cols[2] == getpass.getuser() and cols[3].startswith("seat"):
            return cols[0]
    return ""


def wait_windows(delay: float) -> str:
    """Первое касание на Windows. Низкоуровневые хуки видят каждое нажатие и помечают те, что
    сделала программа (флаг injected): их пропускаем, как на Linux виртуальные устройства, — иначе
    замок срабатывал бы от нажатий самого JustDay."""
    import ctypes
    from ctypes import wintypes

    user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
    proc_t = ctypes.WINFUNCTYPE(wintypes.LPARAM, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
    user32.SetWindowsHookExW.argtypes = [ctypes.c_int, proc_t, wintypes.HINSTANCE, wintypes.DWORD]
    user32.SetWindowsHookExW.restype = wintypes.HHOOK
    user32.CallNextHookEx.argtypes = [wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
    user32.CallNextHookEx.restype = wintypes.LPARAM
    kernel32.GetModuleHandleW.restype = wintypes.HINSTANCE
    armed_at, hit = time.monotonic() + delay, []

    def hook(who: str, flags_at: int, injected: int):
        def proc(code, wp, lp):
            flags = ctypes.c_uint32.from_address(lp + flags_at).value
            if code == 0 and not hit and not flags & injected and time.monotonic() >= armed_at:
                hit.append(who)
                user32.PostQuitMessage(0)
            return user32.CallNextHookEx(None, code, wp, lp)
        return proc_t(proc)

    # Смещение поля flags: KBDLLHOOKSTRUCT — vk, scan, flags; MSLLHOOKSTRUCT — x, y, data, flags.
    procs = [hook("клавиатура", 8, 0x10), hook("мышь", 12, 0x1)]
    me = kernel32.GetModuleHandleW(None)
    hooks = [user32.SetWindowsHookExW(13, procs[0], me, 0), user32.SetWindowsHookExW(14, procs[1], me, 0)]
    msg = wintypes.MSG()
    while not hit and user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
        pass
    for h in hooks:
        user32.UnhookWindowsHookEx(h)
    return hit[0] if hit else ""


def _shoot_and_lock_windows(stamp: str) -> None:
    """Камера Qt (её везёт JustDay.exe; отдельно — pip install PySide6), замок — LockWorkStation.

    Замок после первого кадра или через 3 с: запертый стол может отнять камеру у программ, и тогда
    не осталось бы ни одного лица."""
    import ctypes

    lock = ctypes.windll.user32.LockWorkStation
    try:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtCore import QTimer
        from PySide6.QtGui import QGuiApplication
        from PySide6.QtMultimedia import QCamera, QMediaCaptureSession, QMediaDevices, QVideoSink
    except ImportError:
        lock()
        return
    if QMediaDevices.defaultVideoInput().isNull():
        lock()
        return
    app = QGuiApplication.instance() or QGuiApplication([])
    cam, sink, session = QCamera(), QVideoSink(), QMediaCaptureSession()
    session.setCamera(cam)
    session.setVideoSink(sink)
    st = {"n": 0, "saved": 0, "last": 0.0, "locked": False}

    def lock_once():
        if not st["locked"]:
            st["locked"] = True
            lock()

    def frame(f):
        st["n"] += 1
        if st["n"] < 10 or time.monotonic() - st["last"] < 1:  # первые кадры тёмные, потом раз в секунду
            return
        st["last"] = time.monotonic()
        st["saved"] += 1
        f.toImage().save(str(OUT / f"{stamp}_{st['saved']}.jpg"))
        lock_once()
        if st["saved"] >= 4:
            app.quit()

    sink.videoFrameChanged.connect(frame)
    QTimer.singleShot(3000, lock_once)
    QTimer.singleShot(15000, app.quit)
    cam.start()
    app.exec()
    cam.stop()
    lock_once()


def alarm(who: str) -> None:
    stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    OUT.mkdir(parents=True, exist_ok=True)
    if WINDOWS:
        _shoot_and_lock_windows(stamp)
    else:
        # Камера и замок одновременно: снимок занимает ~2 с, замок ждать не должен. Четыре кадра раз
        # в секунду: первый — лицо в момент касания, следующие — как он смотрит на замок. Первые
        # кадры камеры тёмные, пока не выставится экспозиция, поэтому 10 пропускаем.
        cam = subprocess.Popen(["ffmpeg", "-loglevel", "error", "-f", "v4l2", "-video_size", "1280x720",
                                "-i", "/dev/video0", "-vf", r"select=gte(n\,10),fps=1", "-frames:v", "4",
                                str(OUT / f"{stamp}_%d.jpg")])
        sid = seat_session()
        subprocess.run(["loginctl", "lock-session", *([sid] if sid else [])])
        cam.wait(timeout=30)
    with open(OUT / "журнал.txt", "a", encoding="utf-8") as log:
        log.write(f"{stamp}  тронули: {who}; экран заперт; фото {stamp}_1..4.jpg\n")
    # Его нет дома: фото должно дойти до телефона сразу, а не ждать, пока он вернётся к экрану.
    # Отправка — после замка и записи на диск: без сети фото всё равно останутся.
    try:
        from justday import telegram  # есть только рядом с JustDay; без него фото остаются на диске
        shots = sorted(OUT.glob(f"{stamp}_*.jpg"))
        for i, shot in enumerate(shots[:2]):
            telegram.photo(shot, f"Филин: тронули {who}, экран заперт ({stamp})" if i == 0 else "")
    except Exception as e:  # сеть, токен, что угодно: замок уже сработал
        with open(OUT / "журнал.txt", "a", encoding="utf-8") as log:
            log.write(f"{stamp}  в телеграм не ушло: {e}\n")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--delay", type=float, default=15)
    delay = ap.parse_args().delay
    if WINDOWS:
        print(f"слушаю клавиатуру и мышь; включаюсь через {delay:.0f} с", flush=True)
        who = wait_windows(delay)
        if who:
            alarm(who)
            print(f"сработал: {who}; фото в {OUT}", flush=True)
        return
    fds = devices()
    if not fds:
        raise SystemExit("нет доступа ни к одной мыши или клавиатуре")
    print(f"слушаю: {', '.join(sorted(set(fds.values())))}; включаюсь через {delay:.0f} с", flush=True)
    armed_at = time.monotonic() + delay
    while True:
        ready, _, _ = select.select(list(fds), [], [])
        for fd in ready:
            data = os.read(fd, EVENT.size * 64)
            hit = any(EVENT.unpack_from(data, i)[2] in TOUCH for i in range(0, len(data), EVENT.size))
            if hit and time.monotonic() >= armed_at:
                alarm(fds[fd])
                print(f"сработал: {fds[fd]}; фото в {OUT}", flush=True)
                return


if __name__ == "__main__":
    main()
