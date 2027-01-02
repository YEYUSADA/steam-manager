"""组装 Windows 便携版分发包与源码包（在项目根目录运行）。

用法（先确保已用 PyInstaller 构建 ``dist/steam-manager/``）::

    .venv/Scripts/python.exe -X utf8 packaging/assemble_dist.py

产物：
- ``dist/steam-manager/``：可直接运行的便携版目录（exe + 使用说明 + 开始使用.cmd + 示例配置）
- ``dist/steam-manager-v0.7.7-win64.zip``：便携版压缩包（解压后双击 开始使用.cmd）
- ``dist/steam-manager-v0.7.7-source.zip``：源码包（不含任何本地数据/报告/虚拟环境）
"""

from __future__ import annotations

import os
import shutil
import sys
import zipfile
from pathlib import Path

VERSION = "0.7.7"
ROOT = Path(__file__).resolve().parent.parent
# 默认打包 ROOT/dist/steam-manager；可用环境变量指向别处的已构建目录（例如旧目录正被占用时）
DIST_DIR = Path(os.environ.get("STEAM_MANAGER_DIST_DIR") or (ROOT / "dist" / "steam-manager"))
FRIEND_GUIDE = ROOT / "packaging" / "FRIEND_GUIDE.txt"
SOURCE_INCLUDE = [
    "steam_manager",
    "tests",
    "pyproject.toml",
    "requirements.txt",
    "config.example.yaml",
    "README.md",
    ".gitignore",
]
SOURCE_PACKAGING_FILES = [
    "entry.py",
    "开始使用.cmd",
    "命令行菜单.cmd",
    "build_exe.cmd",
    "FRIEND_GUIDE.txt",
    "assemble_dist.py",
    "icon.svg",
    "app.ico",
    "icon.png",
    "generate_icons.py",
]


def _ignored(path: Path) -> bool:
    name = path.name
    return name in {"__pycache__", ".pytest_cache", ".ruff_cache"} or name.endswith(".pyc")


def assemble_portable() -> None:
    """把文档、启动脚本等复制进 dist/steam-manager（不覆盖 exe 与 _internal）。"""
    if not (DIST_DIR / "steam-manager.exe").is_file():
        raise SystemExit("未找到 dist/steam-manager/steam-manager.exe，请先运行 PyInstaller 构建")
    guide_text = FRIEND_GUIDE.read_text(encoding="utf-8")
    with open(DIST_DIR / "使用说明.txt", "w", encoding="utf-8-sig", newline="\r\n") as handle:
        handle.write(guide_text)
    shutil.copyfile(ROOT / "config.example.yaml", DIST_DIR / "config.example.yaml")
    shutil.copyfile(ROOT / "README.md", DIST_DIR / "README-完整版.md")
    shutil.copyfile(ROOT / "packaging" / "开始使用.cmd", DIST_DIR / "开始使用.cmd")
    shutil.copyfile(ROOT / "packaging" / "命令行菜单.cmd", DIST_DIR / "命令行菜单.cmd")


def zip_portable() -> Path:
    """打包便携版目录；压缩包内顶层目录为 steam-manager-v0.7.7-win64。"""
    archive = ROOT / "dist" / f"steam-manager-v{VERSION}-win64.zip"
    top = f"steam-manager-v{VERSION}-win64"
    if archive.exists():
        archive.unlink()
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for path in sorted(DIST_DIR.rglob("*")):
            if path.is_file():
                zf.write(path, f"{top}/{path.relative_to(DIST_DIR).as_posix()}")
    return archive


def zip_source() -> Path:
    """打包源码（不含任何本地数据、报告、构建产物与虚拟环境）。"""
    archive = ROOT / "dist" / f"steam-manager-v{VERSION}-source.zip"
    top = f"steam-manager-v{VERSION}"
    if archive.exists():
        archive.unlink()
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for rel in SOURCE_INCLUDE:
            src = ROOT / rel
            if src.is_dir():
                for path in sorted(src.rglob("*")):
                    if path.is_file() and not _ignored(path):
                        zf.write(path, f"{top}/{path.relative_to(ROOT).as_posix()}")
            elif src.is_file():
                zf.write(src, f"{top}/{rel}")
        for name in SOURCE_PACKAGING_FILES:
            path = ROOT / "packaging" / name
            if path.is_file():
                zf.write(path, f"{top}/packaging/{name}")
    return archive


def main() -> int:
    assemble_portable()
    portable = zip_portable()
    source = zip_source()
    print(f"便携版目录：{DIST_DIR}")
    print(f"便携版压缩包：{portable}（{portable.stat().st_size / 1024 / 1024:.1f} MB）")
    print(f"源码压缩包：{source}（{source.stat().st_size / 1024:.0f} KB）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
