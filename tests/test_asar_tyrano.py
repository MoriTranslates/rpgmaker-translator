"""Electron-packed TyranoScript games: unpacking, and the text they hold."""

import hashlib
import json
import os
import struct

import pytest

from translator import TYRANO_CODE_RE, asar
from translator.engine_handler import detect_engine
from translator.tyranoscript import TyranoScriptParser

KS = ("*start\n#勝\nおはよう[p]\n"
      "[delay speed=100]ふーん[resetdelay][r]なに？[p]\n"
      "[wait time=400][er]いたいた[p]\n"
      "[wait time=400][chara_show name=\"遥\"]まって[p]\n"
      "[wait time=10][chara_hide name=\"遥\"]\n")
LANG = ('window.tyrano_lang = {\n    word: {\n'
        '        go_title: "タイトルに戻ります。",\n'
        '        not_go_title: "戻りません。",\n'
        '        "quoted": "確認",\n    },\n};\n')
FILES = {
    "package.json": b'{"name": "g", "main": "main.js"}',
    "data/scenario/first.ks": KS.encode(),
    "data/scenario/empty.ks": b"",
    "data/fgimage/顔 [1]&.png": b"\x89PNG" * 1000,
    "data/system/Config.tjs": ";System.title=花嫁\n".encode(),
    "tyrano/lang.js": LANG.encode(),
}


def _pack(files, edit=None):
    """Independent of translator.asar: laid out as electron/asar does."""
    tree, blob = {"files": {}}, b""
    for path, data in files.items():
        node = tree
        *dirs, name = path.split("/")
        for d in dirs:
            node = node["files"].setdefault(d, {"files": {}})
        node["files"][name] = {
            "size": len(data), "offset": str(len(blob)),
            "integrity": {"algorithm": "SHA256",
                          "hash": hashlib.sha256(data).hexdigest()}}
        blob += data
    if edit:
        edit(tree)
    js = json.dumps(tree, ensure_ascii=False).encode()
    pad = b"\0" * (-len(js) % 4)
    n = len(js) + len(pad)
    return struct.pack("<4I", 4, n + 8, n + 4, len(js)) + js + pad + blob


@pytest.fixture
def game(tmp_path):
    g = tmp_path / "game"
    (g / "resources").mkdir(parents=True)
    (g / "Game.exe").write_bytes(b"MZ")
    (g / "resources" / "app.asar").write_bytes(_pack(FILES))
    return g


def _res(game):
    return sorted(p.name for p in (game / "resources").iterdir())


def test_unpack_writes_every_file_and_keeps_the_archive(game):
    before = (game / "resources" / "app.asar").read_bytes()
    assert TyranoScriptParser.find_asar(str(game))
    assert asar.unpack_app(str(game)) == len(FILES)
    for path, data in FILES.items():
        assert (game / "resources" / "app" / path).read_bytes() == data
    assert _res(game) == ["app", "app.asar.bak"]
    assert (game / "resources" / "app.asar.bak").read_bytes() == before
    assert detect_engine(str(game)).key == "tyranoscript"
    assert TyranoScriptParser.find_asar(str(game)) is None


def _flip_last_byte(data):
    return data[:-1] + bytes([data[-1] ^ 1])


@pytest.mark.parametrize("damage", [_flip_last_byte, lambda d: d[:-5],
                                    lambda d: d[:40], lambda d: b""])
def test_damaged_archive_changes_nothing(game, damage):
    arc = game / "resources" / "app.asar"
    arc.write_bytes(damage(arc.read_bytes()))
    with pytest.raises(asar.AsarError):
        asar.unpack_app(str(game))
    assert _res(game) == ["app.asar"]


@pytest.mark.parametrize("name", [
    "..", ".", "", "a/b", "a\\b", "C:evil", "x\0y", "trail.", "trail "])
def test_unsafe_names_are_refused(game, name):
    def edit(tree):
        tree["files"][name] = {"size": 0, "offset": "0"}
    (game / "resources" / "app.asar").write_bytes(_pack(FILES, edit))
    with pytest.raises(asar.AsarError):
        asar.unpack_app(str(game))
    assert _res(game) == ["app.asar"]


@pytest.mark.parametrize("item", [
    {"link": "../../x"}, {"size": 5, "offset": "-3"}, {"size": -1, "offset": "0"},
    {"size": 1}, {"size": 10**12, "offset": "0"}, [], {"files": []}])
def test_bad_entries_are_refused(game, item):
    def edit(tree):
        tree["files"]["bad"] = item
    (game / "resources" / "app.asar").write_bytes(_pack(FILES, edit))
    with pytest.raises(asar.AsarError):
        asar.unpack_app(str(game))
    assert _res(game) == ["app.asar"]


def test_names_differing_only_in_case_are_refused(game):
    (game / "resources" / "app.asar").write_bytes(
        _pack({**FILES, "PACKAGE.json": b"x"}))
    with pytest.raises(asar.AsarError, match="keep apart"):
        asar.unpack_app(str(game))


def test_files_kept_outside_the_archive_are_copied(game):
    def edit(tree):
        tree["files"]["native.node"] = {"size": 3, "unpacked": True}
    (game / "resources" / "app.asar").write_bytes(_pack(FILES, edit))
    side = game / "resources" / "app.asar.unpacked"
    side.mkdir()
    (side / "native.node").write_bytes(b"abc")
    asar.unpack_app(str(game))
    assert (game / "resources" / "app" / "native.node").read_bytes() == b"abc"


def test_cancel_and_disk_full_leave_the_game_alone(game, monkeypatch):
    with pytest.raises(asar.AsarCancelled):
        asar.unpack_app(str(game), lambda _d, _t: False)
    assert _res(game) == ["app.asar"]
    usage = type("U", (), {"free": 1000})()
    monkeypatch.setattr(asar.shutil, "disk_usage", lambda _p: usage)
    with pytest.raises(asar.AsarError, match="disk space"):
        asar.unpack_app(str(game))
    assert _res(game) == ["app.asar"]


def test_leftover_of_a_killed_unpack_is_replaced(game):
    tmp = game / "resources" / "app.rmt-tmp"
    tmp.mkdir()
    (tmp / "half").write_bytes(b"x")
    asar.unpack_app(str(game))
    assert not (game / "resources" / "app" / "half").exists()


def test_failed_rename_is_reported_and_finished_next_time(game, monkeypatch):
    """Game still running: the archive is locked, and it would win."""
    real = os.rename

    def locked(src, dst):
        if str(dst).endswith(".bak"):
            raise PermissionError("in use")
        real(src, dst)
    monkeypatch.setattr(asar.os, "rename", locked)
    with pytest.raises(asar.AsarError, match="Close the game"):
        asar.unpack_app(str(game))
    monkeypatch.setattr(asar.os, "rename", real)
    edited = game / "resources" / "app" / "data" / "scenario" / "first.ks"
    edited.write_text("translated", encoding="utf-8")
    asar.unpack_app(str(game))
    assert edited.read_text(encoding="utf-8") == "translated"
    assert _res(game) == ["app", "app.asar.bak"]


def test_game_update_never_overwrites_translated_files(game):
    asar.unpack_app(str(game))
    (game / "resources" / "app.asar").write_bytes(_pack(FILES))
    with pytest.raises(asar.AsarError, match="unpacked before"):
        asar.unpack_app(str(game))
    assert _res(game) == ["app", "app.asar", "app.asar.bak"]


def test_foreign_app_folder_is_refused(game):
    (game / "resources" / "app").mkdir()
    with pytest.raises(asar.AsarError, match="wasn't unpacked"):
        asar.unpack_app(str(game))
    assert _res(game) == ["app", "app.asar"]


def test_other_electron_apps_are_not_offered(game):
    (game / "resources" / "app.asar").write_bytes(_pack({"main.js": b"x"}))
    assert TyranoScriptParser.find_asar(str(game)) is None


# ── Text ─────────────────────────────────────────────────────────────

def test_translate_export_and_restore_in_the_unpacked_folder(game):
    asar.unpack_app(str(game))
    app = game / "resources" / "app"
    p = TyranoScriptParser()
    entries = p.load_project(str(game))
    texts = {e.original for e in entries}
    assert "[delay speed=100]ふーん[resetdelay][r]なに？[p]" in texts
    assert "[wait time=400][er]いたいた[p]" in texts
    assert not any("chara_" in t for t in texts)     # unprotected tag: left
    assert {"タイトルに戻ります。", "戻りません。", "確認", "花嫁"} <= texts

    english = {
        "おはよう[p]": "Morning[p]",
        "[delay speed=100]ふーん[resetdelay][r]なに？[p]":
            "[delay speed=100]Hmm[resetdelay][r]What?[p]",
        "タイトルに戻ります。": "Return to title?",
        "戻りません。": "Staying.",
    }
    for e in entries:
        if e.original in english:
            e.translation, e.status = english[e.original], "translated"
    p.save_project(str(game), entries)
    p.save_project(str(game), entries)               # re-export is stable
    ks = (app / "data/scenario/first.ks").read_text(encoding="utf-8")
    assert "\n[delay speed=100]Hmm[resetdelay][r]What?[p]\n" in ks
    assert "\n[wait time=400][er]いたいた[p]\n" in ks
    lang = (app / "tyrano/lang.js").read_text(encoding="utf-8")
    assert ' go_title: "Return to title?"' in lang
    assert ' not_go_title: "Staying."' in lang
    assert '"quoted": "確認"' in lang

    p.restore_originals(str(game))
    assert (app / "data/scenario/first.ks").read_bytes().decode() \
        .replace("\r\n", "\n") == KS
    assert (app / "tyrano/lang.js").read_bytes() == FILES["tyrano/lang.js"]


def test_timing_tags_are_protected_but_commands_are_not():
    text = "[wait time=400]a[delay speed=1]b[resetdelay][er][erase][waitse]"
    assert TYRANO_CODE_RE.findall(text) == [
        "[wait time=400]", "[delay speed=1]", "[resetdelay]", "[er]"]


# ── Window ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("answer_yes", [True, False])
def test_open_project_offers_to_unpack(qapp, monkeypatch, tmp_path, game,
                                       answer_yes):
    from translator.widgets import main_window as mw

    from qt_helpers import dispose_main_window
    settings = tmp_path / "_settings.json"
    settings.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(mw.MainWindow, "_SETTINGS_FILE", str(settings))
    monkeypatch.setattr(mw.AIClient, "is_available", lambda self: False)
    monkeypatch.setattr(mw.AIClient, "list_models", lambda self: [])
    box = mw.QMessageBox.StandardButton
    asked, loaded = [], []
    monkeypatch.setattr(
        mw.QMessageBox, "question",
        lambda _p, title, *a, **k: (asked.append(title),
                                    box.Yes if answer_yes else box.No)[1])

    class Stop(Exception):
        pass

    def load(_self, path):
        loaded.append(path)
        raise Stop
    monkeypatch.setattr(mw.MainWindow, "_load_entries", load)
    win = mw.MainWindow()
    try:
        if answer_yes:
            with pytest.raises(Stop):
                win._open_project_path(str(game))
            assert win._project_type == "tyranoscript"
        else:
            win._open_project_path(str(game))
    finally:
        dispose_main_window(win)
    assert asked == ["Unpack TyranoScript Game?"]
    assert bool(loaded) is answer_yes
    assert _res(game) == (["app", "app.asar.bak"] if answer_yes
                          else ["app.asar"])
