"""Hanpaper (한페이퍼) desktop app: the local server in a native window
(Edge WebView2 on Windows, WKWebView on macOS, WebKitGTK or Qt WebEngine on Linux).

  python hanpaper/app.py                 from source
  Hanpaper.exe / Hanpaper.app / Hanpaper installed

One instance per user: starting it again brings the open window to the front.
"""
import json
import os
import pathlib
import subprocess
import sys
import threading
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import paths  # noqa: E402

RUNNING = os.path.join(paths.DATA, "running.json")
WINSTATE = os.path.join(paths.DATA, "window.json")


def _already_running():
    """Ask a running copy (if any) to show itself. True when it answered."""
    try:
        info = json.load(open(RUNNING, encoding="utf-8"))
        req = urllib.request.Request(f"http://127.0.0.1:{info['port']}/api/focus", b"{}",
                                     {"Content-Type": "application/json", "X-PB-Token": info["token"]})
        urllib.request.urlopen(req, timeout=2)
        return True
    except Exception:  # noqa: BLE001  no running copy (or a stale file)
        return False


def _hwnd():
    import ctypes
    from ctypes import wintypes
    u32, me, found = ctypes.windll.user32, os.getpid(), []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def each(h, _):
        pid = wintypes.DWORD()
        u32.GetWindowThreadProcessId(h, ctypes.byref(pid))
        if pid.value == me and u32.IsWindowVisible(h) and u32.GetWindowTextLengthW(h):
            found.append(h)
        return True
    u32.EnumWindows(each, 0)
    return found[0] if found else None


def _caption(dark, color):
    """Windows 11: title bar in the app's colour so frame and page read as one surface."""
    if not paths.WIN:
        return
    try:
        import ctypes
        hwnd = _hwnd()
        if not hwnd:
            return
        dwm = ctypes.windll.dwmapi
        v = ctypes.c_int(1 if dark else 0)
        dwm.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(v), 4)
        if color and color.startswith("#") and len(color) == 7:
            r, g, b = int(color[1:3], 16), int(color[3:5], 16), int(color[5:7], 16)
            c = ctypes.c_int(r | (g << 8) | (b << 16))
            dwm.DwmSetWindowAttribute(hwnd, 35, ctypes.byref(c), 4)
            t = ctypes.c_int(0xF0F0F0 if dark else 0x1F1F1F)
            dwm.DwmSetWindowAttribute(hwnd, 36, ctypes.byref(t), 4)
    except Exception:  # noqa: BLE001
        pass


def _system_dark():
    if paths.WIN:
        try:
            import winreg
            k = winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize")
            return winreg.QueryValueEx(k, "AppsUseLightTheme")[0] == 0
        except OSError:
            return False
    if paths.MAC:
        try:
            r = subprocess.run(["defaults", "read", "-g", "AppleInterfaceStyle"], capture_output=True, text=True, timeout=2)
            return "Dark" in r.stdout
        except Exception:  # noqa: BLE001
            return False
    return _linux_dark() if paths.LINUX else False


def _linux_dark():
    """GTK_THEME if set by hand, then the xdg portal, then gsettings."""
    theme = os.environ.get("GTK_THEME", "")              # e.g. Adwaita:dark, set by hand; it wins
    if theme:
        return "dark" in theme.lower()

    def ask(cmd):
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=2)
            return r.stdout.strip() if r.returncode == 0 else ""
        except (OSError, subprocess.TimeoutExpired):
            return ""

    # the xdg portal: what GNOME, KDE and most Wayland desktops report (1 = prefer dark, 2 = prefer light)
    out = ask(["gdbus", "call", "--session", "--dest", "org.freedesktop.portal.Desktop",
               "--object-path", "/org/freedesktop/portal/desktop",
               "--method", "org.freedesktop.portal.Settings.Read", "org.freedesktop.appearance", "color-scheme"])
    if "uint32 1" in out:
        return True
    if "uint32 2" in out:
        return False
    out = ask(["gsettings", "get", "org.gnome.desktop.interface", "color-scheme"])
    if "dark" in out:
        return True
    return "dark" in ask(["gsettings", "get", "org.gnome.desktop.interface", "gtk-theme"]).lower()


def reveal(path):
    path = os.path.abspath(path)
    try:
        if paths.WIN:
            subprocess.Popen(["explorer", "/select,", os.path.normpath(path)])
            return
        if paths.MAC:
            subprocess.Popen(["open", "-R", path])
            return
    except OSError:
        return
    # Linux: the file manager selects the file (FileManager1 over D-Bus); without one, just open the folder
    try:
        r = subprocess.run(["gdbus", "call", "--session", "--dest", "org.freedesktop.FileManager1",
                            "--object-path", "/org/freedesktop/FileManager1",
                            "--method", "org.freedesktop.FileManager1.ShowItems", f"['{pathlib.Path(path).as_uri()}']", ""],
                           capture_output=True, timeout=5)
        if r.returncode == 0:
            return
    except (OSError, subprocess.TimeoutExpired):
        pass
    try:
        subprocess.Popen(["xdg-open", path if os.path.isdir(path) else os.path.dirname(path)])
    except OSError:
        pass


def _documents():
    """The Documents folder; on Linux it can be localized (e.g. ~/문서), so ask xdg-user-dir."""
    if paths.LINUX:
        try:
            r = subprocess.run(["xdg-user-dir", "DOCUMENTS"], capture_output=True, text=True, timeout=2)
            d = r.stdout.strip()
            if d and os.path.isdir(d) and os.path.realpath(d) != os.path.realpath(os.path.expanduser("~")):
                return d
        except (OSError, subprocess.TimeoutExpired):
            pass
    d = os.path.join(os.path.expanduser("~"), "Documents")
    return d if os.path.isdir(d) else os.path.expanduser("~")


def main():
    if "--agy-guard" in sys.argv[1:]:                   # the bundled app doubles as the Antigravity tool-blocking hook
        import agyguard
        raise SystemExit(agyguard.main())
    if _already_running():
        return
    if paths.LINUX:
        try:  # the Wayland app id / X11 class, so the .desktop file and window rules can match "hanpaper"
            from gi.repository import GLib
            GLib.set_prgname("hanpaper")
            GLib.set_application_name(paths.APP_NAME)
        except Exception:  # noqa: BLE001
            pass
    import webview
    import server

    srv, port = server.make_server(8790)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    json.dump({"port": port, "token": server.TOKEN, "pid": os.getpid()}, open(RUNNING, "w", encoding="utf-8"))

    try:
        geo = json.load(open(WINSTATE, encoding="utf-8"))
    except (OSError, ValueError):
        geo = {}
    dark = _system_dark()
    wayland = paths.LINUX and bool(os.environ.get("WAYLAND_DISPLAY"))   # no global window positions there
    num = lambda v: isinstance(v, int) and not isinstance(v, bool)        # noqa: E731
    ww = geo["w"] if num(geo.get("w")) and geo["w"] > 0 else 1560
    wh = geo["h"] if num(geo.get("h")) and geo["h"] > 0 else 960
    wx = geo.get("x") if not wayland and num(geo.get("x")) else None
    wy = geo.get("y") if not wayland and num(geo.get("y")) else None
    window = webview.create_window(
        paths.APP_NAME, f"http://127.0.0.1:{port}/",
        width=ww, height=wh, x=wx, y=wy,
        maximized=bool(geo.get("max")), min_size=(1100, 680), text_select=True,
        background_color="#17181b" if dark else "#f5f5f2")

    fd = getattr(webview, "FileDialog", None)          # newer pywebview; the *_DIALOG constants are deprecated
    _OPEN, _SAVE = (fd.OPEN, fd.SAVE) if fd else (webview.OPEN_DIALOG, webview.SAVE_DIALOG)

    def pick():
        r = window.create_file_dialog(_OPEN, allow_multiple=False, file_types=("논문 파일 (*.pdf;*.zip;*.tar.gz;*.tgz;*.tar;*.gz;*.tex;*.docx)", "PDF (*.pdf)", "LaTeX 소스 (*.zip;*.tar.gz;*.tgz;*.tar;*.gz;*.tex)", "Word (*.docx)", "모든 파일 (*.*)"))
        f = (r if isinstance(r, str) else (r[0] if r else "")) or ""
        return os.path.normpath(f) if f else ""

    def save(name):
        start = _documents()
        ext = os.path.splitext(name)[1].lower() or ".pdf"
        label = {".pdf": "PDF (*.pdf)", ".zip": "LaTeX 소스 압축 (*.zip)", ".docx": "Word (*.docx)", ".md": "Markdown (*.md)"}.get(ext, f"(*{ext})")
        r = window.create_file_dialog(_SAVE, directory=start if os.path.isdir(start) else "", save_filename=name,
                                      file_types=(label,))
        f = (r if isinstance(r, str) else (r[0] if r else "")) or ""
        if not f:
            return ""
        return f if f.lower().endswith(ext) else f + ext

    def focus():
        try:
            window.restore()
            window.show()
        except Exception:  # noqa: BLE001
            pass
        if paths.WIN:
            import ctypes
            h = _hwnd()
            if h:
                if ctypes.windll.user32.IsIconic(h):
                    ctypes.windll.user32.ShowWindow(h, 9)
                ctypes.windll.user32.SetForegroundWindow(h)

    server.HOOKS.update(app=True, pick=pick, save=save, focus=focus, reveal=reveal, theme=lambda d, c: _caption(bool(d), c))

    maxed = {"on": bool(geo.get("max"))}
    # Size and position are recorded as they change: on GTK, closing handlers run on the GUI thread, where
    # reading window.width / window.x waits for that same thread and the window never closes.
    # Each event handler runs on its own thread, and GTK can report the maximized size just before the
    # maximized state; that change is undone when the state follows right after, so the normal size is kept.
    lock = threading.Lock()
    last = {}
    undo = {"at": 0.0, "prev": {}}

    def note(**kv):
        with lock:
            if maxed["on"]:
                return
            undo.update(at=time.monotonic(), prev=dict(last))
            last.update(kv)

    def on_maximized(*a):
        with lock:
            maxed["on"] = True
            if time.monotonic() - undo["at"] < 0.5:
                last.clear()
                last.update(undo["prev"])

    def on_restored(*a):
        with lock:
            maxed["on"] = False

    def on_closing():
        try:
            with lock:
                st = dict(geo, max=maxed["on"])
                st.update(last)
            json.dump(st, open(WINSTATE, "w", encoding="utf-8"))
        except Exception:  # noqa: BLE001
            pass
        return True

    window.events.resized += lambda w, h: note(w=w, h=h)
    if not wayland:
        window.events.moved += lambda x, y: note(x=x, y=y)
    window.events.maximized += on_maximized
    window.events.restored += on_restored
    window.events.closing += on_closing
    window.events.shown += lambda *a: _caption(dark, "#17181b" if dark else "#f5f5f2")

    start_kw = {"private_mode": False, "storage_path": os.path.join(paths.DATA, "webview"), "debug": "--debug" in sys.argv}
    if paths.LINUX:
        icon = os.path.join(paths.STATIC, "logo.png")
        if os.path.isfile(icon):
            start_kw["icon"] = icon
        if os.environ.get("HANPAPER_GUI"):                # gtk or qt, to pick a backend by hand
            start_kw["gui"] = os.environ["HANPAPER_GUI"]
    try:
        webview.start(**start_kw)
    except Exception as ex:
        if paths.LINUX:
            sys.stderr.write(
                f"Hanpaper: Linux WebView 백엔드를 시작하지 못했습니다 ({ex}).\n"
                "GTK 백엔드(PyGObject + webkit2gtk-4.1) 또는 Qt 백엔드(qtpy + PySide6 / PyQt6-WebEngine)를 설치하거나,\n"
                "브라우저 모드로 실행하세요: python hanpaper/server.py\n"
            )
            raise SystemExit(1)
        raise
    finally:
        try:
            os.remove(RUNNING)
        except OSError:
            pass


if __name__ == "__main__":
    main()
