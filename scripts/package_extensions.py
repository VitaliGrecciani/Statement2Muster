"""Build reproducible upload archives from the reviewed extension runtime only."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from build_firefox_extension import ROOT_DIR, CHROME_DIR, FIREFOX_DIR, build_firefox_extension

RUNTIME = (
    "manifest.json", "background.js", "sidepanel.html", "styles.css", "app.js",
    "icon_16.png", "icon_48.png", "icon_128.png", "logo.svg",
    "lib/pdf.min.js", "lib/pdf.worker.min.js", "lib/LICENSE-pdfjs.txt",
)


def runtime_bytes(source: Path, name: str) -> bytes:
    data = (source / name).read_bytes()
    if name.endswith((".html", ".js", ".css", ".json", ".svg")) and not name.startswith("lib/"):
        return data.replace(b"\r\n", b"\n")
    return data


def package(source: Path, browser: str, dest: Path) -> Path:
    version = json.loads((source / "manifest.json").read_text(encoding="utf-8"))["version"]
    target = dest / f"statement2muster-{browser}-v{version}.zip"
    stage = target.with_suffix(".zip.tmp")
    with ZipFile(stage, "w", compression=ZIP_DEFLATED) as archive:
        for name in RUNTIME:
            info = ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            data = runtime_bytes(source, name)
            archive.writestr(info, data, compress_type=ZIP_DEFLATED, compresslevel=9)
    with ZipFile(stage) as archive:
        if archive.testzip() or archive.namelist() != list(RUNTIME):
            raise ValueError(f"{browser} package failed integrity check")
        for name in RUNTIME:
            if archive.read(name) != runtime_bytes(source, name):
                raise ValueError(f"Unexpected bytes in {name}")
    stage.replace(target)
    return target


if __name__ == "__main__":
    build_firefox_extension(check_only=True)
    dist = ROOT_DIR / "dist"
    dist.mkdir(exist_ok=True)
    for folder, browser in [(CHROME_DIR, "chrome"), (FIREFOX_DIR, "firefox")]:
        z = package(folder, browser, dist)
        print(hashlib.sha256(z.read_bytes()).hexdigest(), z.name)
