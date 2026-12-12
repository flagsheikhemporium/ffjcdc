# free signals: https://194-242-56-10.sslip.io/m/gh
"""Allowlisted, regular-file-only downloads with resolved directory boundaries."""
import json
import os
import re
import stat
from contextlib import ExitStack
from pathlib import Path, PurePosixPath
from urllib.parse import unquote

from data.config import load_config

BASE = Path(__file__).resolve().parents[2]
_TYPES = {"html": "text/html; charset=utf-8", "json": "application/json; charset=utf-8",
          "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}


def resolve_download(raw_name):
    try:
        name = unquote(raw_name, errors="strict")
    except UnicodeError:
        return None
    if not name or "\\" in name or "\x00" in name:
        return None
    parts = name.split("/")
    if len(parts) != 2 or any(part in ("", ".", "..") for part in parts):
        return None
    relative = PurePosixPath(name)
    if relative.is_absolute():
        return None
    rules = load_config("download_policy").get("directories", {})
    directory_name, filename = parts
    rule = rules.get(directory_name)
    extension = Path(filename).suffix.lstrip(".")
    if not isinstance(rule, dict) or extension not in rule.get("extensions", []) or extension not in _TYPES:
        return None
    root = BASE.resolve()
    output = root / "output"
    directory = output / directory_name
    candidate = directory / filename
    # Reject symlink components as well as traversal; a directory cannot be read.
    if any(path.is_symlink() for path in (output, directory, candidate)):
        return None
    if not directory.resolve().is_relative_to(output.resolve()) or not output.resolve().is_relative_to(root):
        return None
    resolved = candidate.resolve()
    if not resolved.is_relative_to(directory.resolve()) or not resolved.is_file():
        return None
    if directory_name == "exports":
        match = re.fullmatch(r"export_([a-f0-9]{64})\.(xlsx|html)", filename)
        if not match:
            return None
        from deck.services import exports
        cfg = exports.settings()
        job_path = exports._directory(cfg) / (match[1] + ".json")
        try:
            job = json.loads(job_path.read_text(encoding="utf-8"))
            if job.get("state") != "succeeded" or (job.get("result") or {}).get("filename") != filename:
                return None
        except (OSError, ValueError):
            return None
    return resolved, _TYPES[extension]


def read_download(raw_name):
    artifact = resolve_download(raw_name)
    if artifact is None:
        return None
    path, content_type = artifact
    if os.open not in os.supports_dir_fd:
        # Windows lacks openat. Verify the opened file identity before reading
        # bytes, including when a path component changed after validation.
        with path.open("rb") as handle:
            opened = os.fstat(handle.fileno())
            current = path.stat(follow_symlinks=False)
            if (not stat.S_ISREG(current.st_mode) or path.resolve() != path
                    or (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino)):
                return None
            return handle.read(), content_type
    # Keep every directory anchored by its descriptor. O_NOFOLLOW also protects
    # the gap between validation and opening against a replaced symlink.
    directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    file_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    with ExitStack() as stack:
        output_fd = os.open(BASE.resolve() / "output", directory_flags)
        stack.callback(os.close, output_fd)
        directory_fd = os.open(path.parent.name, directory_flags, dir_fd=output_fd)
        stack.callback(os.close, directory_fd)
        file_fd = os.open(path.name, file_flags, dir_fd=directory_fd)
        stack.callback(os.close, file_fd)
        if not stat.S_ISREG(os.fstat(file_fd).st_mode):
            return None
        with os.fdopen(os.dup(file_fd), "rb") as handle:
            return handle.read(), content_type
