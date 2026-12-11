# PyInstaller spec for Hanpaper (한페이퍼) (Windows .exe folder, macOS .app bundle, Linux bundle)
#   Windows: packaging\build.bat      macOS: packaging/build_mac.sh      Linux: packaging/build_linux.sh
import os
import sys

ROOT = os.path.abspath(os.path.join(SPECPATH, ".."))
SRC = os.path.join(ROOT, "hanpaper")
WIN = sys.platform == "win32"
MAC = sys.platform == "darwin"
LINUX = sys.platform.startswith("linux")
LINUX_GUI = os.environ.get("HANPAPER_LINUX_GUI", "qt").lower()
ICON = os.path.join(SPECPATH, "hanpaper.icns" if MAC else ("hanpaper.png" if LINUX else "hanpaper.ico"))

datas = [(os.path.join(SRC, "static"), "hanpaper/static")]
hidden = ["server", "papers", "pdfcore", "llm", "chat", "settings", "updates", "paths", "sources", "texsrc", "docxsrc", "latex", "synctex", "agyguard",
          "pymupdf", "anthropic", "openai", "lxml.etree"]
excludes = ["tkinter", "matplotlib", "numpy.tests", "pytest", "IPython"]

if MAC:
    hidden += ["webview.platforms.cocoa"]
elif WIN:
    hidden += ["webview.platforms.winforms", "webview.platforms.edgechromium", "clr"]
elif LINUX:
    if LINUX_GUI == "gtk":
        hidden += ["webview.platforms.gtk", "gi"]
        excludes += ["PyQt5", "PyQt6", "PySide2", "PySide6", "qtpy", "webview.platforms.qt"]
    else:
        hidden += ["webview.platforms.qt", "qtpy", "PySide6.QtWebEngineWidgets", "PySide6.QtWebEngineCore",
                   "PySide6.QtWebChannel", "PySide6.QtNetwork"]
        excludes += ["gi", "webview.platforms.gtk", "PyQt5", "PyQt6", "PySide2"]

a = Analysis([os.path.join(SRC, "app.py")], pathex=[SRC], datas=datas, hiddenimports=hidden, excludes=excludes)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="Hanpaper",
          icon=ICON if (not LINUX and os.path.exists(ICON)) else None,
          console=False, version=os.path.join(SPECPATH, "version.txt") if WIN else None)
coll = COLLECT(exe, a.binaries, a.datas, name="Hanpaper")
if MAC:
    app = BUNDLE(coll, name="Hanpaper.app", icon=ICON if os.path.exists(ICON) else None, bundle_identifier="io.github.mingjaam.hanpaper",
                 info_plist={"CFBundleDisplayName": "한페이퍼", "CFBundleShortVersionString": "1.2.2", "NSHighResolutionCapable": True,
                             "CFBundleDocumentTypes": [{"CFBundleTypeName": "PDF", "LSItemContentTypes": ["com.adobe.pdf"], "CFBundleTypeRole": "Viewer"}]})
