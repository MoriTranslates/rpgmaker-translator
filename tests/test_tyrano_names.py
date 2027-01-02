"""TyranoScript: names step, speaker lines, and lines the engine would drop."""

import pytest

from translator.project_model import TranslationEntry, TranslationProject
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


@pytest.mark.parametrize("tag, name, expected", [
    ("#山田 太郎", "山田 太郎", "#Taro Yamada"),
    ("#山田　太郎:smile", "山田　太郎", "#Taro Yamada:smile"),
    ("#山田: happy", "山田", "#Taro Yamada: happy"),
    ("# 山田", "山田", "# Taro Yamada")])
def test_speaker_tags_with_spaces_stay_tags(game, tag, name, expected):
    """Regression: these were read as dialogue and exported as "_#Taro"."""
    scene = game / "data/scenario/first.ks"
    scene.write_text(f"*start\n{tag}\nおはよう[p]\n", encoding="utf-8")
    entries = TyranoScriptParser().load_project(str(game))
    assert [e.original for e in entries if e.field == "dialog"] == ["おはよう[p]"]
    assert name in [e.original for e in entries if e.file == NAMES_FILE]
    # A 1.3.0 save holds the tag as a dialogue line: ignored, not an error
    old = TranslationEntry(id="first.ks/line_2", file="first.ks", field="dialog",
                           original=tag, translation="#Old", status="translated")
    for e in entries:
        if e.original == name:
            e.translation, e.status = "Taro Yamada", "translated"
    TyranoScriptParser().save_project(str(game), entries + [old])
    assert scene.read_text(encoding="utf-8").splitlines()[1] == expected


def test_lines_moved_onto_a_speaker_tag_are_reported(game):
    """Regression: a game update that shifts the lines dropped the
    translations without a word."""
    from translator import game_io
    scene = game / "data/scenario/first.ks"
    scene.write_text("*s\n#\nおはよう[p]\n#\nうん[p]\n", encoding="utf-8")
    entries = TyranoScriptParser().load_project(str(game))
    for e in entries:
        if e.field == "dialog":
            e.translation, e.status = "English", "translated"
    scene.write_text("*s\n[cm]\n#\nおはよう[p]\n#\nうん[p]\n", encoding="utf-8")
    with pytest.raises(game_io.PartialExportError, match="first.ks: 2 translated"):
        TyranoScriptParser().save_project(str(game), entries)


@pytest.mark.parametrize("tag", [
    '[ptext layer="1" text="開始" x="1"]', '[glink text="開始" target="a"]'])
@pytest.mark.parametrize("english, written", [
    ("Start now", "Start&nbsp;now"), (" Start\nnow ", "Start&nbsp;now"),
    ("&f.x", "＆f.x")])
def test_labels_and_choices_are_exported(game, tag, english, written):
    """Regression: [ptext] labels were translated but never written."""
    scene = game / "data/scenario/first.ks"
    scene.write_text(f"*start\n{tag}\n", encoding="utf-8")
    assert _export(game, {"開始": english})[1] == tag.replace("開始", written)


def test_lang_js_escapes_and_repeated_keys(game):
    """Escaped quotes used to end the text early and broke the file."""
    lang = game / "tyrano" / "lang.js"
    source = ('var l = {word: {\n  esc: "「\\"保存\\"」します",\n'
              '  // go: "古い",\n'
              '  "two": "一行\\n二行",\n  go: "進む",\n  odd: "\\x41です",\n'
              '}, other: {\n  go: "別",\n}};\n')
    lang.write_text(source, encoding="utf-8")
    entries = [e for e in TyranoScriptParser().load_project(str(game))
               if e.file == "_system/lang.js"]
    assert [e.original for e in entries] == ["「\"保存\"」します", "一行\n二行", "進む"]
    for e, english in zip(entries, ['Save "it"', "One\nTwo", "Go"]):
        e.translation, e.status = english, "translated"
    for _ in range(2):       # no "text changed" error, and the same twice
        TyranoScriptParser().save_project(str(game), entries)
        assert lang.read_text(encoding="utf-8") == (
            source.replace('「\\"保存\\"」します', 'Save \\"it\\"')
            .replace("一行\\n二行", "One\\nTwo").replace("進む", "Go"))


def test_js_text():
    from translator.tyranoscript import _js_text
    assert _js_text(r"it\'s") == "it's"
    assert _js_text(r"a\\'b") == "a\\'b"         # a backslash, then a quote
    assert _js_text(r"\x41") is None


def test_approved_name_replaces_an_older_glossary_term(win, monkeypatch):
    """The name step shows "Masaru" (corrected in the table): Apply means it,
    also when the glossary and the definition still say "Katsu"."""
    _translate_names(win, 勝="Masaru", 瑞希="Mizuki")
    jname = win.project.get_entry_by_id("defs.ks/jname/瑞希")
    jname.translation, jname.status = "Miharu", "translated"
    win.project.glossary["勝"] = "Katsu"
    _dialog(monkeypatch, {})
    win._check_names()
    assert win.client.glossary["勝"] == "Masaru"
    assert jname.translation == "Mizuki"


@pytest.mark.parametrize("english, written", [
    ("One\\n\\nTwo", "One\\n\\nTwo"), ('A "b"', 'A \\"b\\"')])
def test_lang_js_entry_of_an_older_save_is_still_written(game, english, written):
    """Older saves hold the text as it is in the file, backslashes included."""
    lang = game / "tyrano" / "lang.js"
    lang.write_text('var l = {a: "一行\\n\\n二行"};\n', encoding="utf-8")
    entry = TranslationEntry(
        id="_system/lang.js/a", file="_system/lang.js", field="system_ui",
        original="一行\\n\\n二行", translation=english, status="translated")
    TyranoScriptParser().save_project(str(game), [entry])
    assert lang.read_text(encoding="utf-8") == 'var l = {a: "%s"};\n' % written


def test_no_names_warning_only_when_there_are_names(win, monkeypatch):
    from translator.widgets import main_window as mw
    asked, started = [], []
    monkeypatch.setattr(mw.QMessageBox, "warning", lambda *a, **k: (
        asked.append(1), mw.QMessageBox.StandardButton.No)[1])
    monkeypatch.setattr(win, "_start_batch", lambda **k: started.append(k))
    win._batch_translate_dialogue()
    assert asked == [1] and started == []
    win.project.entries = [e for e in win.project.entries if e.file != NAMES_FILE]
    win._batch_translate_dialogue()
    assert asked == [1] and started == [{"mode": "dialogue"}]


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
