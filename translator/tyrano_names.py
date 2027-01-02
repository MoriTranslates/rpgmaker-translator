"""Character names in TyranoScript games: find them, and write them back.

A speaker is a ``#name`` line. If a ``[chara_new name=...]`` defines that
name, the game shows the character's jname; any other ``#name`` is shown as
written, so its text has to be translated in place.

Every speaker becomes one entry in the made-up file ``_names``. These are
translated before the dialogue and fill the glossary, so a name is spelled
the same way in every line.
"""

import re
from collections import Counter

from . import JAPANESE_RE
from .project_model import TranslationEntry

NAMES_FILE = "_names"

# Speaker tag: #name, #name:face or # (clear). To the engine every line that
# starts with # is one, also with spaces in it: "#山田 太郎", "#勝: happy"
SPEAKER_RE = re.compile(r'^#\s*([^:]*?)\s*(?::.*)?$')
_ISCRIPT_START = re.compile(r'^\s*\[iscript\]', re.IGNORECASE)
_ISCRIPT_END = re.compile(r'^\s*\[endscript\]', re.IGNORECASE)

# Tags that use a speaker's name as an ID (sprites, automatic voices)
_NAME_ID_RE = re.compile(
    r'[\[@](?:chara_new|voconfig)\b[^\]]*?\bname\s*=\s*'
    r'(?:"([^"]*)"|([^\s"\]]+))', re.IGNORECASE)
_JNAME_RE = re.compile(r'jname="([^"]+)"')

# Two speakers talking at once: 勝＆ひばり
_JOIN_RE = re.compile(r'\s*[＆&]\s*')

# Kana in front of a name suffix; what part of it is the name is decided by
# how often each ending occurs (see called_names)
_CALLED_RE = re.compile(r'([ぁ-んァ-ヴー]{2,8})(?=くん|ちゃん|君)')
_MIN_CALLS = 5
# Family words and the like that also take ちゃん / くん
_NOT_NAMES = ("にい", "ねえ", "ねー", "にー", "じい", "ばあ", "かあ", "とう",
              "あか", "わん", "にゃん")


def _script_free(lines):
    """(index, line) of the lines outside [iscript] blocks."""
    in_script = False
    for i, line in enumerate(lines):
        if _ISCRIPT_START.match(line):
            in_script = True
        elif _ISCRIPT_END.match(line):
            in_script = False
        elif not in_script:
            yield i, line


def called_names(texts) -> list[str]:
    """Kana names the dialogue uses with くん/ちゃん (まさる in まさるくん).

    Japanese has no spaces, so "でもまさるくん" has to be cut: the longest
    ending that is nearly as common as its last two characters is the name.
    """
    ends: Counter = Counter()
    for text in texts:
        for run in _CALLED_RE.findall(text):
            for n in range(2, min(5, len(run)) + 1):
                ends[run[-n:]] += 1
    names = []
    for short, count in ends.most_common():
        if len(short) != 2 or count < _MIN_CALLS:
            continue
        best = max((e for e, c in ends.items()
                    if e.endswith(short) and c >= count * 0.6), key=len)
        if not best.startswith("お") and not best.endswith(_NOT_NAMES):
            names.append(best)
    return names


def name_entries(texts: list[str]) -> list[TranslationEntry]:
    """One entry per speaker and per name used in the dialogue.

    ``texts`` are the contents of the game's .ks files.
    """
    speakers: dict[str, list[str]] = {}     # name -> a few lines they say
    dialogue = []
    for text in texts:
        speaker = ""
        for _i, line in _script_free(text.splitlines()):
            line = line.strip()
            m = SPEAKER_RE.match(line)
            if m:
                speaker = m.group(1)
                if JAPANESE_RE.search(speaker):
                    speakers.setdefault(speaker, [])
            elif line and line[0] not in ";*@[" and JAPANESE_RE.search(line):
                dialogue.append(line)
                if len(speakers.get(speaker, [0] * 3)) < 3:
                    speakers[speaker].append(re.sub(r'\[[^\]]*\]', ' ', line))
    called = called_names(dialogue)
    hint = ("Names used in the dialogue: " + ", ".join(called) + "\n"
            if called else "")

    def entry(name, context):
        return TranslationEntry(
            id=f"{NAMES_FILE}/speaker/{name}", file=NAMES_FILE,
            field="speaker_name", original=name, status="untranslated",
            context=context)

    entries = []
    for name, lines in speakers.items():
        parts = _JOIN_RE.split(name)
        if len(parts) > 1 and all(p in speakers for p in parts):
            continue      # put together from its parts on export
        entries.append(entry(name, hint + "They say: " + " / ".join(lines)
                             if lines else hint))
    entries += [entry(name, "Name used in the dialogue")
                for name in called if name not in speakers]
    return entries


class SpeakerWriter:
    """Translates ``#name`` lines on export."""

    def __init__(self, texts: list[str], entries: list[TranslationEntry]):
        # Names other tags look up: changing them would lose the character's
        # sprite or voice, and the game shows their (translated) jname anyway
        self._ids = {a or b for text in texts
                     for a, b in _NAME_ID_RE.findall(text)}
        jnames = {j for text in texts for j in _JNAME_RE.findall(text)}
        done = [e for e in entries
                if e.translation and e.status in ("translated", "reviewed")]
        self._names = {e.original: e.translation for e in done
                       if e.file == NAMES_FILE and e.original not in jnames}
        # "#jname" finds its character by jname: follow that translation
        self._names.update({e.original: e.translation for e in done
                            if e.field == "jname" and e.original in jnames})

    def _translate(self, name: str) -> str:
        text = self._names.get(name, "")
        if not text:
            parts = _JOIN_RE.split(name)
            if len(parts) > 1 and all(p in self._names for p in parts):
                text = " & ".join(self._names[p] for p in parts)
        # ":" starts the face name, brackets a tag
        return re.sub(r'[:\[\]\s]+', ' ', text).strip()

    def write(self, lines: list[str]) -> list[str]:
        """``lines`` (with line ends) with the speaker names translated."""
        out = list(lines)
        for i, line in _script_free(lines):
            m = SPEAKER_RE.match(line.strip())
            if m and m.group(1) and m.group(1) not in self._ids:
                new = self._translate(m.group(1))
                if new:
                    # Only "#" and spaces come before the name
                    out[i] = line.replace(m.group(1), new, 1)
        return out
