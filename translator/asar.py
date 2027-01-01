"""Electron ``app.asar`` archives: read the index and unpack a packed game.

Format (github.com/electron/asar, README "Format")::

    u32 4 | u32 header_size | u32 payload_size | u32 json_length | JSON | files

``header_size`` counts everything after the first 8 bytes up to the file
data, so the data starts at ``8 + header_size``.  Offsets in the JSON are
decimal strings relative to that point.

Electron loads ``resources/app.asar`` in preference to a ``resources/app``
folder (checked with Electron 24), so an unpacked copy is only used once the
archive has another name.  :func:`unpack_app` therefore unpacks to a
temporary folder, checks it, puts it in place and only then renames the
archive to ``app.asar.bak``.  Nothing is deleted; to undo, remove the ``app``
folder and rename the archive back.
"""

import hashlib
import json
import os
import shutil
import struct
from typing import Callable, NamedTuple

_CHUNK = 1 << 20
_MAX_HEADER = 256 << 20
_MARKER = ".rmt-unpacked.json"
_BAD_CHARS = set('/\\:*?"<>|')

ProgressCb = Callable[[int, int], bool | None]


class AsarError(OSError):
    """The archive can't be read or unpacked; the message is for the user."""


class AsarCancelled(Exception):
    """The progress callback asked to stop; nothing was changed."""


class AsarFile(NamedTuple):
    path: str            # forward slashes, relative
    size: int
    offset: int          # absolute position in the archive (-1: unpacked)
    sha256: str          # "" when the archive has no hash for it


class AsarIndex(NamedTuple):
    files: list[AsarFile]
    header_sha256: str


def _check_name(name: str, where: str) -> None:
    """Refuse names that could leave the target folder or that Windows
    would silently change (trailing dot or space)."""
    if (not name or name in (".", "..") or name[-1] in ". "
            or any(c in _BAD_CHARS or ord(c) < 32 for c in name)):
        raise AsarError(f"The archive holds an unsafe file name: "
                        f"{where + name!r}")


def read_index(asar_path: str) -> AsarIndex:
    """Read and validate the archive's file list."""
    total = os.path.getsize(asar_path)
    with open(asar_path, "rb") as f:
        head = f.read(16)
        if len(head) != 16:
            raise AsarError("Not an asar archive (file too short).")
        magic, header_size, _payload, json_len = struct.unpack("<4I", head)
        if (magic != 4 or json_len + 8 > header_size
                or 8 + header_size > total or json_len > _MAX_HEADER):
            raise AsarError("Not an asar archive, or the file is damaged.")
        raw = f.read(json_len)
    try:
        root = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise AsarError("The archive's file list is damaged.") from exc

    base = 8 + header_size
    files: list[AsarFile] = []
    seen: set[str] = set()
    stack = [("", root)]
    while stack:
        prefix, node = stack.pop()
        children = node.get("files") if isinstance(node, dict) else None
        if not isinstance(children, dict):
            raise AsarError("The archive's file list is damaged.")
        for name, item in children.items():
            _check_name(name, prefix)
            path = prefix + name
            key = path.casefold()
            if key in seen:
                raise AsarError(f"The archive holds two files that Windows "
                                f"can't keep apart: {path}")
            seen.add(key)
            if not isinstance(item, dict):
                raise AsarError("The archive's file list is damaged.")
            if "files" in item:
                stack.append((path + "/", item))
                continue
            if "link" in item:
                raise AsarError(f"The archive holds a link ({path}), which "
                                "isn't supported.")
            try:
                size = int(item["size"])
                offset = (-1 if item.get("unpacked")
                          else base + int(item["offset"]))
            except (KeyError, TypeError, ValueError) as exc:
                raise AsarError(f"Damaged archive entry: {path}") from exc
            if size < 0 or (offset != -1
                            and (offset < base or offset + size > total)):
                raise AsarError(f"The archive is cut short or damaged: {path} "
                                "lies outside it.")
            integrity = item.get("integrity")
            sha = ""
            if (isinstance(integrity, dict)
                    and integrity.get("algorithm") == "SHA256"):
                sha = str(integrity.get("hash") or "").lower()
            files.append(AsarFile(path, size, offset, sha))
    return AsarIndex(files, hashlib.sha256(raw).hexdigest())


def extract(asar_path: str, index: AsarIndex, dest: str,
            progress_cb: ProgressCb | None = None) -> None:
    """Write every file below *dest*, checking sizes and stored hashes.

    *progress_cb(done, total)* gets bytes; returning False cancels.
    """
    total = sum(f.size for f in index.files)
    done = 0
    with open(asar_path, "rb") as arc:
        for item in index.files:
            target = os.path.join(dest, *item.path.split("/"))
            os.makedirs(os.path.dirname(target), exist_ok=True)
            if item.offset == -1:
                src = open(os.path.join(asar_path + ".unpacked",
                                        *item.path.split("/")), "rb")
            else:
                src = arc
                arc.seek(item.offset)
            try:
                digest = hashlib.sha256()
                left = item.size
                with open(target, "xb") as out:
                    while left:
                        block = src.read(min(_CHUNK, left))
                        if not block:
                            raise AsarError(
                                f"The archive ended early at {item.path}.")
                        out.write(block)
                        digest.update(block)
                        left -= len(block)
                        done += len(block)
                        if (progress_cb is not None
                                and progress_cb(done, total) is False):
                            raise AsarCancelled()
            finally:
                if src is not arc:
                    src.close()
            if item.sha256 and digest.hexdigest() != item.sha256:
                raise AsarError(f"{item.path} is damaged in the archive "
                                "(checksum mismatch).")


def app_paths(game_dir: str) -> tuple[str, str, str]:
    """(archive, unpacked folder, renamed archive) of an Electron game."""
    res = os.path.join(game_dir, "resources")
    asar = os.path.join(res, "app.asar")
    return asar, os.path.join(res, "app"), asar + ".bak"


def _marker_matches(app_dir: str, index: AsarIndex) -> bool:
    """True when *app_dir* is our own complete copy of this very archive."""
    try:
        with open(os.path.join(app_dir, _MARKER), encoding="utf-8") as f:
            return json.load(f).get("header_sha256") == index.header_sha256
    except (OSError, ValueError, AttributeError):
        # No readable marker = not known to be ours; the caller then refuses
        return False


def unpack_app(game_dir: str, progress_cb: ProgressCb | None = None) -> int:
    """Turn resources/app.asar into a resources/app folder the game loads.

    Returns the number of files.  Raises AsarError/OSError with the game
    still running from its original archive, or AsarCancelled.
    """
    asar, app, bak = app_paths(game_dir)
    index = read_index(asar)
    if os.path.lexists(bak):
        raise AsarError(
            "This game was unpacked before, but it has an app.asar again "
            "(probably a game update). The game runs that archive and would "
            "ignore translations in the unpacked folder.\n\n"
            "To translate the new version, move these out of the resources "
            "folder, then open the game again:\n"
            "  - app\n  - app.asar.bak")
    if os.path.lexists(app):
        # Ours, from a run that stopped before the rename: just finish it
        if not _marker_matches(app, index):
            raise AsarError(
                "The resources folder already has an 'app' folder that "
                "wasn't unpacked from this app.asar. Move it away, then "
                "open the game again.")
    else:
        tmp = app + ".rmt-tmp"
        if os.path.lexists(tmp):
            shutil.rmtree(tmp)          # leftover of an interrupted unpack
        need = sum(f.size for f in index.files) + (100 << 20)
        free = shutil.disk_usage(os.path.dirname(app)).free
        if free < need:
            raise AsarError(
                f"Not enough disk space: unpacking needs about "
                f"{need / 2**30:.1f} GB, {free / 2**30:.1f} GB is free.")
        try:
            os.mkdir(tmp)
            extract(asar, index, tmp, progress_cb)
            with open(os.path.join(tmp, _MARKER), "x", encoding="utf-8") as f:
                json.dump({"header_sha256": index.header_sha256}, f)
            os.rename(tmp, app)
        except BaseException:
            # Best effort: a leftover is removed by the next attempt, and
            # the original error matters more than a failed cleanup.
            shutil.rmtree(tmp, ignore_errors=True)
            raise
    try:
        os.rename(asar, bak)
    except OSError as exc:
        raise AsarError(
            "The files were unpacked, but app.asar couldn't be renamed, so "
            "the game would still use the original. Close the game if it's "
            f"running, then open it here again to finish.\n\n({exc})"
        ) from exc
    return len(index.files)
