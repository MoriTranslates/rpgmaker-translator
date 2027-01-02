"""TyranoScript: names step, speaker lines, and lines the engine would drop."""

import pytest

from translator.project_model import TranslationProject
from translator.tyrano_names import NAMES_FILE, called_names, name_entries
from translator.tyranoscript import TyranoScriptParser

DEFS = ('[chara_new name="瑞希" jname="瑞希" storage="a.png"]\n'
        '[chara_new name="hero" jname="主人公" storage="b.png"]\n'
        '[voconfig name="声" vostorage="v{number}.ogg"]\n')
SCENE = """*start|はじめ
#勝
おはよう、みずきくん[p]
#瑞希:smile
ぷっ[p]
#勝:sad
ぷっ[p]
#勝＆瑞希
でもみずきくんは[r]みずきくんだ[p]
#勝＆謎
みずきくんとみずきくん[p]
#主人公
うん[p]
#声
はい[p]
#？
だれ[p]
#
[iscript]
#勝
[endscript]
  だめ[p]
"""


@pytest.fixture
def game(tmp_path):
    scenario = tmp_path / "data" / "scenario"
    scenario.mkdir(parents=True)
    (tmp_path / "data" / "system").mkdir()
    (tmp_path / "data" / "system" / "Config.tjs").write_text(";x=1\n", encoding="utf-8")
    (tmp_path / "tyrano").mkdir()
    (scenario / "defs.ks").write_text(DEFS, encoding="utf-8")
    (scenario / "first.ks").write_text(SCENE, encoding="utf-8")
    return tmp_path


def _export(game, english, parser=None):
    entries = TyranoScriptParser().load_project(str(game))
    for e in entries:
        text = english.get(e.original)
        if text:
            e.translation, e.status = text, "translated"
    # A fresh parser: what a resumed project exports with
    (parser or TyranoScriptParser()).save_project(str(game), entries)
    return (game / "data/scenario/first.ks").read_text(encoding="utf-8").splitlines()


# ── Finding names ───────────────────────────────────────────────────

def test_names_come_first_and_once(game):
    entries = TyranoScriptParser().load_project(str(game))
    names = [e.original for e in entries if e.file == NAMES_FILE]
    assert names == ["勝", "瑞希", "勝＆謎", "主人公", "声", "みずき"]
    assert [e.file for e in entries[:len(names)]] == [NAMES_FILE] * len(names)
    assert all(e.field == "speaker_name" for e in entries[:len(names)])
    assert "みずき" in entries[0].context and "おはよう" in entries[0].context
    assert len({e.id for e in entries}) == len(entries)


def test_called_names_are_cut_out_of_the_sentence():
    texts = ["でもまさるくんは", "まさるくん！", "ねえまさるくん", "あのまさるくん",
             "そうだよまさるくん", "はるかちゃん"] + ["おにいちゃん、おかあちゃん"] * 9
    assert called_names(texts) == ["まさる"]     # はるか: only once; no family words
    assert called_names([]) == [] and name_entries([]) == []


# ── Export ──────────────────────────────────────────────────────────

ENGLISH = {"勝": "Masaru", "瑞希": "Mizuki", "主人公": "Hero", "声": "Voice",
           "ぷっ[p]": "*Pfft*[p]", "だめ[p]": "@home; no[p]",
           "はい[p]": "#1, yes[p]", "うん[p]": ";) yes[p]"}


def test_speaker_lines(game):
    lines = _export(game, ENGLISH)
    assert lines[1] == "#Masaru"
    assert lines[3] == "#瑞希:smile"       # defined: the sprite is found by it
    assert lines[5] == "#Masaru:sad"       # the face stays
    assert lines[7] == "#Masaru & Mizuki"
    assert lines[9] == "#勝＆謎"           # half known: left alone
    assert lines[11] == "#Hero"            # a jname: follows the definition
    assert lines[13] == "#声"              # voices are looked up by it
    assert lines[15] == "#？"
    assert lines[19] == "#勝"              # inside [iscript]
    defs = (game / "data/scenario/defs.ks").read_text(encoding="utf-8")
    assert 'name="瑞希" jname="Mizuki"' in defs and 'name="声"' in defs


@pytest.mark.parametrize("name, expected", [
    ("Masaru: [x]\n y", "#Masaru x y"), (" ", "#勝"), ("", "#勝")])
def test_odd_name_translations_keep_the_tag_valid(game, name, expected):
    assert _export(game, {"勝": name})[1] == expected


def test_lines_the_engine_would_drop_are_escaped(game):
    lines = _export(game, ENGLISH)
    assert lines[4] == lines[6] == "_*Pfft*[p]"
    assert lines[12] == "_;) yes[p]" and lines[14] == "_#1, yes[p]"
    assert lines[21] == "  _@home; no[p]"
    assert lines[0] == "*start|はじめ"     # real labels are untouched
    assert len(lines) == len(SCENE.splitlines())


def test_reexport_and_restore(game):
    first = _export(game, {})
    assert first == SCENE.splitlines()
    entries = TyranoScriptParser().load_project(str(game))
    for e in entries:
        if e.original in ENGLISH:
            e.translation, e.status = ENGLISH[e.original], "translated"
    p = TyranoScriptParser()
    p.save_project(str(game), entries)
    once = (game / "data/scenario/first.ks").read_bytes()
    p.save_project(str(game), entries)
    assert (game / "data/scenario/first.ks").read_bytes() == once
    # A save without names can still get them from the backup
    assert "勝" not in [e.original for e in p.load_names(str(game))]
    assert "勝" in [e.original for e in p.load_names(str(game), prefer_backup=True)]
    p.restore_originals(str(game))
    assert (game / "data/scenario/first.ks").read_text(encoding="utf-8") == SCENE


# ── Window ──────────────────────────────────────────────────────────

@pytest.fixture
def win(qapp, game, monkeypatch):
    from qt_helpers import dispose_main_window
    from translator.widgets import main_window as mw
    window = mw.MainWindow()
    window._sync_project_type("tyranoscript")
    window._general_glossary = {}
    window.project = TranslationProject(
        entries=window.handler.load_project(str(game)),
        project_path=str(game), project_type="tyranoscript")
    window.project._build_index()
    monkeypatch.setattr(window, "_autosave", lambda *a, **k: None)
    yield window
    dispose_main_window(window)


def _dialog(monkeypatch, edits, accept=True):
    from translator.widgets import main_window as mw
    shown = []

    class Dialog(mw.SpeakerGenderDialog):
        def exec(self):
            shown.append({sp: self.table.item(r, 1).text()
                          for r, sp in enumerate(self._speakers)})
            for jp, en in edits.items():
                self.table.item(self._speakers.index(jp), 1).setText(en)
            return accept
    monkeypatch.setattr(mw, "SpeakerGenderDialog", Dialog)
    return shown


def _translate_names(win, **english):
    for e in win.project.entries:
        if e.file == NAMES_FILE:
            e.translation = english.get(e.original, "X " + e.original)
            e.status = "translated"


def test_checked_names_reach_the_glossary_and_definitions(win, monkeypatch):
    _translate_names(win, 勝="Katsu", 瑞希="Miharu", みずき="Mizuki")
    win.project.glossary["勝"] = "Katsu"           # added while translating
    shown = _dialog(monkeypatch, {"勝": "Masaru", "瑞希": "Mizuki", "声": " "})
    win._check_names()
    assert shown[0]["みずき"] == "Mizuki" and shown[0]["勝"] == "Katsu"
    assert win.project.speaker_genders["みずき"] == "male"      # みずきくん
    for glossary in (win.project.glossary, win.client.glossary):
        assert glossary["勝"] == "Masaru" and glossary["瑞希"] == "Mizuki"
    by_id = {e.id: e for e in win.project.entries}
    assert by_id["_names/speaker/勝"].status == "reviewed"
    assert by_id["_names/speaker/声"].translation == "X 声"   # emptied: kept
    assert by_id["defs.ks/jname/瑞希"].translation == "Mizuki"


def test_skip_keeps_the_models_names(win, monkeypatch):
    _translate_names(win, 勝="Katsu")
    _dialog(monkeypatch, {"勝": "Masaru"}, accept=False)
    win._check_names()
    assert win.project.glossary["勝"] == "Katsu"


def test_no_dialog_without_names_or_for_other_engines(win, monkeypatch):
    shown = _dialog(monkeypatch, {})
    win._check_names()
    _translate_names(win)
    win._sync_project_type("rpgmaker_mv")
    win._check_names()
    assert shown == []


def test_old_save_gets_names_and_exports(win, game, tmp_path, monkeypatch):
    """A 1.3.0 save: no names, and a parser that never loaded the game."""
    for e in win.project.entries:
        if e.original in ENGLISH:
            e.translation, e.status = ENGLISH[e.original], "translated"
    win.project.entries = [e for e in win.project.entries if e.file != NAMES_FILE]
    save = game / "_translation_state.json"
    win.project.save_state(str(save))
    win.handler.parser = TyranoScriptParser()
    assert win._restore_from_state(str(save))
    names = {e.original: e for e in win.project.entries if e.file == NAMES_FILE}
    assert names["瑞希"].translation == "Mizuki"          # from its definition
    assert names["勝"].status == "untranslated"
    assert win.project.get_entry_by_id("_names/speaker/勝") is names["勝"]
    assert win._merge_name_entries() == 0                 # only once
    win.handler.save_project(str(game), win.project.entries)
    text = (game / "data/scenario/first.ks").read_text(encoding="utf-8")
    assert "_*Pfft*[p]" in text


@pytest.mark.parametrize("chained", [True, False])
def test_names_are_checked_when_the_step_finishes(win, monkeypatch, chained):
    calls = []
    monkeypatch.setattr(win, "_check_names", lambda: calls.append("check"))
    monkeypatch.setattr(win, "_deferred_start", lambda fn: calls.append("dialogue"))
    monkeypatch.setattr(win, "_warn_name_collisions", lambda: calls.append("warn"))
    _translate_names(win)
    win._run_kind, win._current_batch_mode = "batch", "db"
    win._batch_all_chained, win._batch_project = chained, win.project
    win._on_batch_finished()
    assert calls == (["check", "dialogue"] if chained else ["check"])


def test_wizard_checks_names_before_the_dialogue(win, monkeypatch):
    from translator.widgets import translation_wizard as tw
    from qt_helpers import dispose
    monkeypatch.setattr(tw.TranslationWizard, "_run_next_step", lambda self: None)
    wizard = tw.TranslationWizard(win)
    try:
        assert "names" in wizard.cb_db.text() and wizard.cb_db.isChecked()
        calls = []
        monkeypatch.setattr(win, "_check_names", lambda: calls.append(1))
        wizard._current_step = tw.WizardStep.TRANSLATE_DB
        wizard._step_index = 0
        win._wizard_active = True
        wizard._on_batch_step_finished()
        assert calls == [1]
    finally:
        dispose(wizard)


@pytest.mark.parametrize("mode, offered", [("db", []), ("dialogue", [1])])
def test_speakers_are_offered_after_their_names(win, monkeypatch, mode, offered):
    calls = []
    monkeypatch.setattr(win, "_ensure_ollama_ready", lambda: True)
    monkeypatch.setattr(win, "_offer_speaker_genders_once", lambda: calls.append(1))
    monkeypatch.setattr(win.engine, "translate_batch", lambda *a, **k: None)
    assert win._start_batch(mode)
    assert calls == offered


def test_batch_all_goes_on_when_names_are_done(win, monkeypatch):
    modes = []
    monkeypatch.setattr(win, "_start_batch",
                        lambda mode="all": modes.append(mode) or True)
    win._batch_translate()
    _translate_names(win)
    win._batch_all_chained = False
    win._batch_translate()
    assert modes == ["db", "all"] and win._batch_all_chained is False
