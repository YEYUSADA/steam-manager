"""功能二：多账号游戏库扫描、家庭库两阶段方案与归属判定。"""

from __future__ import annotations

from steam_manager.library.family import (
    FamilyLibraryService,
    FamilyScanSummary,
    extract_shared_appids,
    extract_shared_appids_from_file,
)
from steam_manager.library.resolver import (
    KIND_DIRECT,
    KIND_FAMILY,
    GameHit,
    LaunchCandidate,
    LibraryResolver,
    Resolution,
)
from steam_manager.library.scanner import LibraryScanner, LibraryScanSummary

__all__ = [
    "FamilyLibraryService",
    "FamilyScanSummary",
    "GameHit",
    "KIND_DIRECT",
    "KIND_FAMILY",
    "LaunchCandidate",
    "LibraryResolver",
    "LibraryScanSummary",
    "LibraryScanner",
    "Resolution",
    "extract_shared_appids",
    "extract_shared_appids_from_file",
]
