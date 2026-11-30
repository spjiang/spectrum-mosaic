"""把本次 amd64 构建里客户机需要替换的文件打成更新包。"""
from __future__ import annotations

import shutil
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ARTIFACTS = ROOT / "release" / "artifacts" / "releases" / "5"
TEMPLATES = ROOT / "release" / "build" / "templates"
DOCS = ROOT / "docs" / "操作文档"
OUT_DIR = ROOT / "update"
STAGE = OUT_DIR / ".stage"
ZIP_PATH = OUT_DIR / "spectrum-mosaic-windows-0.1.0-rc1-update.zip"
MANUAL = OUT_DIR / "更新手册.md"

REPLACEMENTS = {
    "{{VERSION}}": "0.1.0-rc1",
    "{{ARCH}}": "amd64",
    "{{IMAGE_NAME}}": "spectrum-mosaic-worker:0.1.0-rc1-amd64",
    "{{PUSHBROOM_IMAGE}}": "spectrum-mosaic-pushbroom-worker:0.1.0-rc1-amd64",
    "{{PUSHBROOM_ENABLED}}": "true",
    "{{COMPOSE_PROFILES}}": "pushbroom",
    "{{LICENSE_FILE}}": "37f671b2-df15-40f7-b96d-f37856ba5faa.lic",
    "{{CUSTOMER}}": "深圳市中达瑞和科技有限公司",
    "{{LICENSE_CLOCK_TOLERANCE_HOURS}}": "1",
    "{{LICENSE_LEASE_CHECK_INTERVAL_HOURS}}": "6",
    "{{LICENSE_SERVER_URL}}": "http://123.56.26.229:8180",
}

IMAGE_FILES = (
    "worker-image.tar",
    "pushbroom-worker-image.tar",
    "backend-image.tar",
    "frontend-image.tar",
)
TEXT_FILES = (
    ("customer-compose.yml", "docker-compose.yml"),
    ("customer-compose.gpu.yml", "docker-compose.gpu.yml"),
    ("customer-README.md", "README.md"),
    ("customer.env.example", ".env.example"),
)
SCRIPT_FILES = (
    "start.sh",
    "start.ps1",
    "start.cmd",
    "uninstall.sh",
    "uninstall.ps1",
    "uninstall.cmd",
)
DOC_FILES = (
    "拼图服务私有部署操作手册.md",
    "拼图服务WEB操作手册.md",
)


def render(name: str) -> str:
    text = (TEMPLATES / name).read_text(encoding="utf-8")
    for key, value in REPLACEMENTS.items():
        text = text.replace(key, value)
    if "{{" in text:
        raise SystemExit(f"{name} 仍有未替换的占位符")
    return text


def main() -> None:
    log = (ARTIFACTS / "build.log").read_text(encoding="utf-8", errors="replace")
    if "BUILD_OK" not in log.splitlines():
        raise SystemExit("构建尚未成功，不能打包")
    missing = [name for name in IMAGE_FILES if not (ARTIFACTS / name).is_file()]
    if missing:
        raise SystemExit("缺少镜像: " + ", ".join(missing))

    if STAGE.exists():
        shutil.rmtree(STAGE)
    images = STAGE / "images"
    docs = STAGE / "docs"
    images.mkdir(parents=True)
    docs.mkdir()

    for src_name, dst_name in TEXT_FILES:
        (STAGE / dst_name).write_text(render(src_name), encoding="utf-8")
    for name in SCRIPT_FILES:
        if name.endswith(".ps1"):
            text = (TEMPLATES / name).read_text(encoding="utf-8-sig")
            (STAGE / name).write_text(text, encoding="utf-8-sig", newline="\n")
        else:
            shutil.copy2(TEMPLATES / name, STAGE / name)
    (images / "load-images.sh").write_bytes((TEMPLATES / "load-images.sh").read_bytes())
    for name in DOC_FILES:
        shutil.copy2(DOCS / name, docs / name)
    shutil.copy2(MANUAL, STAGE / "更新手册.md")
    for name in IMAGE_FILES:
        shutil.copy2(ARTIFACTS / name, images / name)
        sidecar = ARTIFACTS / f"{name}.arch"
        if sidecar.is_file():
            shutil.copy2(sidecar, images / f"{name}.arch")

    if ZIP_PATH.exists():
        ZIP_PATH.unlink()
    with zipfile.ZipFile(ZIP_PATH, "w", compression=zipfile.ZIP_STORED) as zf:
        for path in STAGE.rglob("*"):
            if path.is_file():
                zf.write(path, path.relative_to(STAGE).as_posix())
    shutil.rmtree(STAGE)
    print(f"PACKAGE {ZIP_PATH} bytes={ZIP_PATH.stat().st_size}")


if __name__ == "__main__":
    main()
