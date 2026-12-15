# PyInstaller spec for the standalone `samurai` binary.
# Build: uv run --group release pyinstaller packaging/samurai.spec

from PyInstaller.utils.hooks import collect_all

datas, binaries, hiddenimports = collect_all("textual")

# Sandbox wordlists are data files the binary must carry: there is no repo
# checkout next to a standalone executable.
datas += [("../src/samurai_ai/assets", "assets")]

# `clang_taint.py` is executed as a subprocess script and read through
# `importlib.resources` at import time, so the frozen binary must carry it as
# a data file — hidden imports alone leave a missing file at startup.
datas += [("../src/samurai_ai/analysis/clang_taint.py", "samurai_ai/analysis")]

a = Analysis(
    ["../src/samurai_ai/__main__.py"],
    pathex=["../src"],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    runtime_hooks=[],
    excludes=["pytest", "mypy", "ruff"],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="samurai",
    debug=False,
    strip=False,
    upx=False,
    console=True,
)
