"""只发现本次 Bug 的修复记录、截图和录屏。"""
from __future__ import annotations

import re
from pathlib import Path

import pmslib


DIRECTORIES = {"docs", "reports", "evidence", "attachments", "screenshots", "videos",
               "artifacts", "修复记录", "附件", "截图", "录屏"}
EXTENSIONS = {".md", ".markdown", ".png", ".jpg", ".jpeg", ".webp", ".gif",
              ".bmp", ".mp4", ".mkv", ".mov", ".webm", ".avi"}


def _discover(root: Path, bug_id: int):
    root = root.absolute()
    if root.resolve() in (Path(root.anchor), Path.home().resolve()) or any(
            p.is_symlink() or p.name.startswith(".") for p in (root, *root.parents)):
        return
    tag = re.compile(r"(?<![a-z0-9])(?:bug|pms)[-_ #]*(\d+)(?![a-z0-9])", re.I)
    target = str(bug_id)
    root_tag = tag.fullmatch(root.name)
    if root_tag and root_tag[1] != target:
        return
    queue = [(root, bool(root_tag), 0)]
    for directory, dedicated, depth in queue:
        for path in sorted(directory.iterdir()):
            if path.name.startswith(".") or path.is_symlink():
                continue
            if depth < 2 and path.is_dir():
                tagged = tag.fullmatch(path.name)
                if tagged and tagged[1] != target:
                    continue
                if tagged or path.name.lower() in DIRECTORIES:
                    queue.append((path, dedicated or bool(tagged), depth + 1))
            elif path.suffix.lower() in EXTENSIONS and path.is_file():
                ids = set(tag.findall(path.stem))
                if ids == {target} or (dedicated and not ids):
                    yield path


def collect(bug_id: int, explicit: list[str], root: Path | None) -> list[Path]:
    """保留显式文件顺序，按文件身份合并自动发现的附件。"""
    files = {}
    try:
        for name in explicit:
            path = Path(name).expanduser().absolute()
            if not path.is_file() or path.is_symlink():
                raise pmslib.PmsError(f"附件不存在或不是普通文件：{name}")
            stat = path.stat()
            files.setdefault((stat.st_dev, stat.st_ino), path)
        if root is not None:
            for path in _discover(root, bug_id):
                stat = path.stat()
                files.setdefault((stat.st_dev, stat.st_ino), path)
    except OSError as error:
        raise pmslib.PmsError(f"无法读取附件路径：{error}") from error
    return list(files.values())
