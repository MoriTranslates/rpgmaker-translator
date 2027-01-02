"""TyranoScript (.ks) parser — extracts translatable text from visual novels.

Handles:
- Dialogue lines (plain text between speaker tags and [p]/[l] breaks)
- Speaker names (jname= definitions and #speaker tags)
- Choice buttons ([glink text="..."])
- Dialog prompts ([dialog text="..."])
- Variable assignments ([eval exp="f.xxx = 'Japanese'"] — displayed via [emb])
- System UI strings (tyrano/lang.js)
- Game title (Config.tjs System.title)
- Inline tags preserved as placeholders: [r], [rr], [l], [p], [emb ...], [heart], etc.
"""

import json
import logging
import os
import re
from pathlib import Path

from . import JAPANESE_RE, TYRANO_CODE_RE, asar, game_io
from .project_model import TranslationEntry
from .tyrano_names import (
    NAMES_FILE, SPEAKER_RE as _SPEAKER_RE, SpeakerWriter, name_entries)

log = logging.getLogger(__name__)

# Inline tags that appear WITHIN dialogue text — must be preserved
# [r] [rr] [l] [p] [emb exp="..."] [heart] [ruby text="..."] [graph ...]
_INLINE_TAG_RE = re.compile(
    r'\[(?:r|rr|l|p|heart|emb\s[^\]]*|ruby\s[^\]]*|graph\s[^\]]*|font\s[^\]]*|resetfont)\]',
    re.IGNORECASE,
)

# Text line whose first character means something else to the engine
_ENGINE_LINE_RE = re.compile(r"(?m)^([^\S\n]*)([*@;#])")

# Full-line command tags — skip these lines entirely
_COMMAND_LINE_RE = re.compile(r'^\s*[\[@]')

# Timing/erase tags that can open a dialogue line: [delay speed=100]text
_TEXT_LEAD_RE = re.compile(
    r'\[(?:wait\s[^\]]*|delay\s[^\]]*|resetdelay|er)\]', re.IGNORECASE)

# lang.js entry: "key": "value" or key: "value"; the value may hold escapes
_LANG_VALUE = r'"((?:[^"\\\n]|\\.)*)"'
_LANG_ENTRY_RE = re.compile(
    r'(?:"(\w+)"|(?<![\w"])([A-Za-z_]\w*))\s*:\s*' + _LANG_VALUE)


def _js_text(raw: str) -> str | None:
    """The text of a double-quoted JS string, None if it has escapes that
    JSON doesn't know (such a string is left alone)."""
    # \' is valid in JS only
    raw = re.sub(r"\\(.)", lambda m: "'" if m.group(1) == "'" else m.group(0), raw)
    try:
        return json.loads(f'"{raw}"', strict=False)
    except ValueError:
        return None


# jname="..." in character definition tags
_JNAME_RE = re.compile(r'jname="([^"]+)"')

# glink/button with text="..." attribute
_GLINK_TEXT_RE = re.compile(r'\[glink\s[^\]]*text="([^"]+)"[^\]]*\]', re.IGNORECASE)

# dialog with text="..." attribute
_DIALOG_TEXT_RE = re.compile(r'\[dialog\s[^\]]*text="([^"]+)"[^\]]*\]', re.IGNORECASE)

# ptext with static text="..." attribute (not &expressions)
_PTEXT_TEXT_RE = re.compile(r'\[ptext\s[^\]]*text="([^"&][^"]*)"[^\]]*\]', re.IGNORECASE)

# Script blocks to skip entirely
_ISCRIPT_START = re.compile(r'^\s*\[iscript\]', re.IGNORECASE)
_ISCRIPT_END = re.compile(r'^\s*\[endscript\]', re.IGNORECASE)

# [eval exp="f.xxx = 'Japanese'"] — variable assignment with JP string value
# Captures: variable name (f.xxx) and string value (Japanese text)
_EVAL_ASSIGN_RE = re.compile(
    r"""\[eval\s+exp="(f\.\w+)\s*=\s*'([^']+)'"\]""", re.IGNORECASE)

# Config.tjs System.title line
_CONFIG_TITLE_RE = re.compile(r'^;System\.title=(.+)$', re.MULTILINE)


def _game_roots(project_dir: str) -> list[str]:
    """Folders that can hold the game's data/ and tyrano/ folders: the
    project itself, an unpacked NW.js exe, an unpacked Electron app.asar."""
    return [project_dir,
            os.path.join(project_dir, "extracted"),
            os.path.join(project_dir, "resources", "app")]


def _split_ks_lines(text: str, keepends: bool = False) -> list[str]:
    """Split .ks text into lines — the ONE splitter used by load and export.

    Entry IDs are ``line_N`` (1-based index into this list), so both sides
    must split identically.
    """
    return text.splitlines(keepends)


def _attr_safe(text: str) -> str:
    """Make a translation safe inside a tag attribute (name="..."/text="...")."""
    return text.replace('"', "'").replace("[", "").replace("]", "")


def _text_attr(text: str) -> str:
    """A translation as the value of text="..." in [glink]/[dialog]/[ptext].

    One line, and spaces as &nbsp; because the engine strips them.  A leading
    "&" would make the engine evaluate the text as an expression.
    """
    text = " ".join(_attr_safe(text).split())
    if text.startswith("&"):
        text = "＆" + text[1:]
    return text.replace(" ", "&nbsp;")


def _js_single_quoted(text: str) -> str:
    """Escape a value for a JS '...' literal inside an exp="..." attribute."""
    return (text.replace('"', "")
                .replace("\\", "\\\\")
                .replace("'", "\\'"))


class TyranoScriptParser:
    """Parser for TyranoScript (.ks) visual novel games."""

    def __init__(self):
        self.context_size = 3
        # name -> jname; export after a resume never ran load_project
        self._char_names = {}

    # ── Public API ─────────────────────────────────────────────

    def load_project(self, project_dir: str) -> list[TranslationEntry]:
        """Load all .ks files from a TyranoScript project.

        Args:
            project_dir: Path to the game root (containing data/scenario/).

        Returns:
            List of TranslationEntry objects.
        """
        scenario_dir = self._find_scenario_dir(project_dir)
        if not scenario_dir:
            return []

        entries = self.load_names(project_dir)
        ks_files = sorted(Path(scenario_dir).rglob("*.ks"))

        # First pass: collect character name definitions
        self._char_names = {}  # name_id -> jname
        for ks_path in ks_files:
            self._scan_char_names(ks_path)

        # Second pass: extract translatable text
        for ks_path in ks_files:
            rel_path = str(ks_path.relative_to(Path(scenario_dir)))
            rel_path = rel_path.replace("\\", "/")
            file_entries = self._parse_ks_file(ks_path, rel_path)
            entries.extend(file_entries)

        # Extract system files (lang.js, Config.tjs)
        data_root = os.path.dirname(scenario_dir)  # data/ directory
        game_root = os.path.dirname(data_root)      # game root
        entries.extend(self._extract_lang_js(game_root))
        entries.extend(self._extract_config_title(data_root))

        return entries

    def load_names(self, project_dir: str,
                   prefer_backup: bool = False) -> list[TranslationEntry]:
        """The game's character names, one entry each (see tyrano_names).

        ``prefer_backup`` reads the untranslated backup when the game was
        already exported.
        """
        scenario_dir = self._find_scenario_dir(project_dir)
        if not scenario_dir:
            return []
        original_dir = os.path.join(
            os.path.dirname(scenario_dir), "scenario_original")
        if prefer_backup and os.path.isdir(original_dir):
            scenario_dir = original_dir
        return name_entries(self._read_all_ks(scenario_dir))

    @staticmethod
    def _read_all_ks(folder: str) -> list[str]:
        texts = []
        for path in sorted(Path(folder).rglob("*.ks")):
            try:
                texts.append(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError) as exc:
                # Same files load_project leaves out
                log.warning("Names: could not read %s: %s", path, exc)
        return texts

    def save_project(self, project_dir: str, entries: list[TranslationEntry]):
        """Write translations back into .ks files.

        Reads from data_original/ backup (creating it on first export),
        then writes translated files to data/scenario/.
        """
        scenario_dir = self._find_scenario_dir(project_dir)
        if not scenario_dir:
            raise FileNotFoundError(
                f"No data/scenario folder found in {project_dir} -- nothing "
                "was exported.")

        # Create backup on first export (atomic: temp dir + rename)
        original_dir = os.path.join(
            os.path.dirname(scenario_dir), "scenario_original")
        manifest = game_io.ExportManifest(original_dir + ".manifest.json")
        manifest.extra_roots.append(project_dir)
        if game_io.backup_tree_once(scenario_dir, original_dir):
            manifest.start_with_backup()
        self.last_export_notes: list[str] = []
        # Files changed outside the translator (game update, hand edit) are
        # not written; their backups are never touched.
        outside = set(game_io.changed_outside(
            game_io.tree_pairs(scenario_dir, original_dir, (".ks",))
            + self._system_pairs(project_dir, manifest), manifest))
        problems: list[str] = []

        # Build eval_var replacement map: 'original_jp' -> 'translated_en'
        # These are used to replace string values in [eval] and [if/elsif]
        eval_var_map: dict[str, str] = {}
        for entry in entries:
            if entry.field == "eval_var" and entry.translation and \
               entry.status in ("translated", "reviewed"):
                eval_var_map[entry.original] = entry.translation

        # Build lookup: file/line_num -> translation
        lookup: dict[str, dict[int, str]] = {}
        # file -> line_num -> (entry id, original): line_N entries are placed
        # by line number, so the line must still hold the original
        line_originals: dict[str, dict[int, tuple[str, str]]] = {}
        changed_lines: dict[str, int] = {}
        for entry in entries:
            if not entry.translation or entry.status not in ("translated", "reviewed"):
                continue
            if entry.field == "eval_var":
                continue  # handled via eval_var_map
            if entry.file.startswith("_system/"):
                continue  # system files handled separately
            if entry.file == NAMES_FILE:
                continue  # speaker names, written by SpeakerWriter
            file_key = entry.file
            # Parse line number from entry ID
            parts = entry.id.rsplit("/", 1)
            if len(parts) == 2 and parts[1].startswith("line_"):
                try:
                    line_num = int(parts[1][5:])
                except ValueError:
                    continue
                lookup.setdefault(file_key, {})[line_num] = entry.translation
                line_originals.setdefault(file_key, {})[line_num] = (
                    entry.id, entry.original)
            elif entry.field == "jname":
                # jname entries: replace in the tag
                lookup.setdefault(file_key, {})[entry.id] = entry.translation
            elif entry.field in ("choice", "ptext"):
                lookup.setdefault(file_key, {})[entry.id] = entry.translation

        speakers = SpeakerWriter(self._read_all_ks(original_dir), entries)

        # Process each .ks file (apply dialogue + eval_var replacements)
        all_ks_files = set()
        for f in Path(original_dir).rglob("*.ks"):
            rel = str(f.relative_to(Path(original_dir))).replace("\\", "/")
            all_ks_files.add(rel)
        # Also include files from lookup that might not need eval_var
        all_ks_files.update(lookup.keys())

        for file_key in sorted(all_ks_files):
            if file_key in outside:
                continue
            src = os.path.join(original_dir, file_key)
            dst = os.path.join(scenario_dir, file_key)
            if not os.path.isfile(src):
                # Not in the backup: never written (its lines are counted)
                if lookup.get(file_key):
                    changed_lines[file_key] = len(lookup[file_key])
                continue

            translations = dict(lookup.get(file_key, {}))

            try:
                with open(src, "r", encoding="utf-8") as f:
                    text = f.read()
            except UnicodeDecodeError:
                with open(src, "r", encoding="shift_jis", errors="replace") as f:
                    text = f.read()
            source_lines = _split_ks_lines(text, keepends=True)
            lines = speakers.write(source_lines)

            if line_originals.get(file_key):
                # Re-parse the source exactly like load did; a line whose
                # text changed (game update / hand edit) keeps the game's
                # text and is reported.  *label and #speaker lines are never
                # written (an old save may still hold one): not a change.
                fresh = {e.id: e.original
                         for e in self._parse_ks_file(Path(src), file_key)}
                for line_num, (eid, orig) in line_originals[file_key].items():
                    if fresh.get(eid) == orig:
                        continue
                    is_label = orig.lstrip().startswith(("*", "#"))
                    if not is_label and translations.get(line_num) != orig:
                        changed_lines[file_key] = (
                            changed_lines.get(file_key, 0) + 1)
                    translations.pop(line_num, None)

            new_lines = []
            for i, line in enumerate(lines):
                line_num = i + 1  # 1-indexed

                if line.strip().startswith("*"):
                    # *label|title lines are never translated (older saves may
                    # still hold a translation for one — ignore it)
                    new_lines.append(line)
                elif line_num in translations:
                    # Dialogue line — replace text content, preserve structure
                    new_lines.append(
                        self._apply_dialogue_translation(
                            line, translations[line_num]) + "\n")
                else:
                    # Check for jname/choice entries by ID
                    for entry_id, trans in translations.items():
                        if isinstance(entry_id, str):
                            if entry_id.startswith(file_key + "/jname/"):
                                old_name = entry_id.split("/jname/", 1)[1]
                                if f'jname="{old_name}"' in line:
                                    line = line.replace(
                                        f'jname="{old_name}"',
                                        f'jname="{_attr_safe(trans)}"')
                            elif entry_id.startswith(file_key + "/choice/"):
                                old_text = entry_id.split("/choice/", 1)[1]
                                if f'text="{old_text}"' in line:
                                    line = line.replace(
                                        f'text="{old_text}"',
                                        f'text="{_text_attr(trans)}"')
                            elif entry_id.startswith(file_key + "/ptext/"):
                                old_text = entry_id.split("/ptext/", 1)[1]
                                if f'text="{old_text}"' in line:
                                    line = line.replace(
                                        f'text="{old_text}"',
                                        f'text="{_text_attr(trans)}"')

                    # Apply eval_var replacements to [eval] and [if/elsif]
                    if eval_var_map:
                        line = self._apply_eval_var_replacements(
                            line, eval_var_map)

                    new_lines.append(line)

            try:
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                game_io.atomic_write_text(dst, "".join(new_lines))
                manifest.record(file_key, dst)
            except OSError as exc:
                problems.append(f"{file_key} ({exc})")

        # Export system files
        n = (0 if "_system/lang.js" in outside
             else self._export_lang_js(project_dir, entries))
        if n:
            changed_lines["tyrano/lang.js"] = n
        if ("_system/Config.tjs" not in outside
                and self._export_config_title(project_dir, entries)):
            changed_lines["system/Config.tjs"] = 1
        # Remember what we wrote, so a later change to these files is told
        # apart from our own output next time
        for key, live, bak in self._system_files(project_dir):
            if os.path.isfile(bak) and key not in outside:
                manifest.record(key, live)
        # finish() only after the system files are written and recorded:
        # they stay in the write-ahead journal if the final save fails
        manifest.finish()
        self._patch_game_fonts(project_dir)
        game_io.raise_export_problems(problems, changed_lines,
                                      outside=sorted(outside),
                                      manifest=manifest)

    def _system_files(self, project_dir: str) -> list:
        """(key, live, .bak) for lang.js and Config.tjs where they exist."""
        out = []
        for sub in _game_roots(project_dir):
            lang = os.path.join(sub, "tyrano", "lang.js")
            if os.path.isfile(lang):
                out.append(("_system/lang.js", lang, lang + ".bak"))
                break
        scenario_dir = self._find_scenario_dir(project_dir)
        if scenario_dir:
            cfg = os.path.join(os.path.dirname(scenario_dir), "system",
                               "Config.tjs")
            if os.path.isfile(cfg):
                out.append(("_system/Config.tjs", cfg, cfg + ".bak"))
        return out

    def _system_pairs(self, project_dir: str, manifest) -> list:
        """System files checked for outside changes: only those this
        version has recorded writing.  (A lang.js translated by an older
        version is English but unknown to the manifest; their .bak copies
        are never written from the live file anyway.)"""
        return [p for p in self._system_files(project_dir)
                if p[0] in manifest.files]

    @staticmethod
    def _patch_game_fonts(project_dir: str):
        """Replace bundled Japanese fonts with a Latin font (Arial).

        TyranoScript games bundle JP .ttf fonts (loaded via @font-face in
        font.css) that render Latin space characters as zero-width, breaking
        all English text spacing.  This replaces each bundled .ttf with a
        copy of Arial so the engine's font-family references still resolve
        but now render Latin text correctly.
        """
        import shutil

        # Find the others/ dir where fonts live
        for base in _game_roots(project_dir):
            others_dir = os.path.join(base, "data", "others")
            if os.path.isdir(others_dir):
                break
        else:
            return

        # System Arial as replacement
        arial_src = os.path.join(os.environ.get("WINDIR", r"C:\Windows"),
                                 "Fonts", "arial.ttf")
        if not os.path.isfile(arial_src):
            return  # non-Windows or Arial missing

        # Find font names referenced in font.css
        font_css = None
        for base in _game_roots(project_dir):
            candidate = os.path.join(base, "tyrano", "font.css")
            if os.path.isfile(candidate):
                font_css = candidate
                break

        target_fonts = []
        if font_css:
            with open(font_css, "r", encoding="utf-8") as f:
                css_text = f.read()
            # Extract .ttf filenames from url("...") declarations
            for m in re.finditer(r'url\(["\']?\.\./data/others/([^"\')\s]+\.ttf)', css_text):
                target_fonts.append(m.group(1))

        # Fallback: replace all .ttf files in others/
        if not target_fonts:
            for f in os.listdir(others_dir):
                if f.lower().endswith(".ttf"):
                    target_fonts.append(f)

        for font_name in target_fonts:
            font_path = os.path.join(others_dir, font_name)
            if not os.path.isfile(font_path):
                continue
            # Backup original
            backup = font_path + ".bak"
            if not os.path.isfile(backup):
                shutil.copy2(font_path, backup)
            # Replace with Arial
            shutil.copy2(arial_src, font_path)

    def restore_originals(self, project_dir: str):
        """Undo every change export made.

        Restores data/scenario/ from scenario_original/, plus each .bak file
        export created (Config.tjs, tyrano/lang.js, bundled .ttf fonts).
        Backups are kept.
        """
        import shutil

        scenario_dir = self._find_scenario_dir(project_dir)
        original_dir = (os.path.join(os.path.dirname(scenario_dir),
                                     "scenario_original")
                        if scenario_dir else None)
        if not original_dir or not os.path.isdir(original_dir):
            raise FileNotFoundError(
                "No scenario_original/ backup exists. "
                "Export to game first to create one.")

        # Copy the backup aside first, then swap; a failure leaves the
        # live folder untouched.
        game_io.restore_tree(original_dir, scenario_dir)

        bak_files = []
        for base in _game_roots(project_dir):
            bak_files.append(os.path.join(base, "tyrano", "lang.js.bak"))
            bak_files.append(
                os.path.join(base, "data", "system", "Config.tjs.bak"))
            others = os.path.join(base, "data", "others")
            if os.path.isdir(others):
                bak_files.extend(os.path.join(others, f)
                                 for f in os.listdir(others)
                                 if f.lower().endswith(".ttf.bak"))
        for bak in bak_files:
            if os.path.isfile(bak):
                shutil.copy2(bak, bak[:-len(".bak")])

    # ── Detection ──────────────────────────────────────────────

    @staticmethod
    def is_tyranoscript_project(path: str) -> bool:
        """Check if a folder looks like a TyranoScript game."""
        for base in _game_roots(path):
            scenario = os.path.join(base, "data", "scenario")
            if game_io.interrupted_swap(scenario):
                # Restore Originals killed mid-swap (read-only check)
                scenario += ".rmt-old"
            if os.path.isdir(scenario):
                return any(f.endswith(".ks") for f in os.listdir(scenario))
        return False

    @staticmethod
    def find_asar(path: str) -> str | None:
        """Path of an Electron resources/app.asar holding a Tyrano game."""
        archive = asar.app_paths(path)[0]
        if not os.path.isfile(archive):
            return None
        try:
            files = asar.read_index(archive).files
        except OSError as exc:
            # Unreadable = not known to be a Tyrano game; the normal
            # "unrecognised folder" handling then applies
            log.warning("Can't read %s: %s", archive, exc)
            return None
        if any(f.path.startswith("data/scenario/") and f.path.endswith(".ks")
               for f in files):
            return archive
        return None

    @staticmethod
    def find_nwjs_exe(path: str) -> str | None:
        """Find an NW.js executable with appended ZIP data in the folder.

        TyranoScript games are typically packaged as NW.js apps where the
        game data is appended to the exe as a ZIP archive.  Returns the
        exe path if found, None otherwise.
        """
        import zipfile
        for f in os.listdir(path):
            if not f.lower().endswith(".exe"):
                continue
            exe_path = os.path.join(path, f)
            try:
                if zipfile.is_zipfile(exe_path):
                    with zipfile.ZipFile(exe_path, "r") as zf:
                        names = zf.namelist()
                        # Check for TyranoScript signature: data/scenario/ in the zip
                        if any(n.startswith("data/scenario/") and n.endswith(".ks")
                               for n in names):
                            return exe_path
            except (OSError, zipfile.BadZipFile):
                continue
        return None

    @staticmethod
    def extract_nwjs(exe_path: str, dest_dir: str,
                     progress_cb=None) -> int:
        """Extract game data from an NW.js executable.

        Args:
            exe_path: Path to the NW.js .exe with appended ZIP.
            dest_dir: Destination folder (typically <game>/extracted/).
            progress_cb: Optional callback(current, total) for progress.

        Returns:
            Number of files extracted.
        """
        import zipfile
        os.makedirs(dest_dir, exist_ok=True)
        with zipfile.ZipFile(exe_path, "r") as zf:
            members = zf.namelist()
            total = len(members)
            for i, member in enumerate(members):
                zf.extract(member, dest_dir)
                if progress_cb and i % 50 == 0:
                    progress_cb(i, total)
            if progress_cb:
                progress_cb(total, total)
        return total

    # ── Internal ───────────────────────────────────────────────

    def _find_scenario_dir(self, project_dir: str) -> str | None:
        """Find the data/scenario/ directory."""
        candidates = [os.path.join(base, "data", "scenario")
                      for base in _game_roots(project_dir)]
        # A Restore Originals killed mid-swap: put the folder back first
        for c in candidates:
            game_io.recover_interrupted_restore(c)
        for c in candidates:
            if os.path.isdir(c):
                return c
        return None

    def _scan_char_names(self, ks_path: Path):
        """Scan a .ks file for character jname definitions."""
        try:
            text = ks_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return
        # Find [chara_new ... name=X ... jname="Y"] and similar
        for line in text.splitlines():
            jname_match = _JNAME_RE.search(line)
            if jname_match:
                # Extract name= attribute
                name_match = re.search(r'\bname="?(\w+)', line)
                if name_match:
                    self._char_names[name_match.group(1)] = jname_match.group(1)

    def _parse_ks_file(self, ks_path: Path, rel_path: str) -> list[TranslationEntry]:
        """Parse a single .ks file and extract translatable entries."""
        try:
            lines = _split_ks_lines(ks_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            return []

        entries = []
        recent_context = []
        current_speaker = ""
        current_speaker_id = ""
        in_script = False
        seen_jnames = set()
        seen_choices = set()
        seen_eval_vars = set()

        for i, line in enumerate(lines):
            line_num = i + 1
            stripped = line.strip()

            # Skip empty lines
            if not stripped:
                continue

            # Skip script blocks
            if _ISCRIPT_START.match(stripped):
                in_script = True
                continue
            if _ISCRIPT_END.match(stripped):
                in_script = False
                continue
            if in_script:
                continue

            # Skip comments and *label|title lines (jump targets, never shown)
            if stripped.startswith(";") or stripped.startswith("*"):
                continue

            # Speaker tag
            speaker_match = _SPEAKER_RE.match(stripped)
            if speaker_match:
                current_speaker_id = speaker_match.group(1)
                current_speaker = self._char_names.get(
                    current_speaker_id, current_speaker_id)
                continue

            # [eval] variable assignments with JP string values
            # e.g. [eval exp="f.mea = 'わたし'"] — displayed via [emb exp="f.mea"]
            eval_match = _EVAL_ASSIGN_RE.search(stripped)
            if eval_match:
                var_name = eval_match.group(1)   # e.g. "f.mea"
                var_value = eval_match.group(2)  # e.g. "わたし"
                if JAPANESE_RE.search(var_value):
                    entry_id = f"{rel_path}/eval/{var_name}/{var_value}"
                    if entry_id not in seen_eval_vars:
                        seen_eval_vars.add(entry_id)
                        entries.append(TranslationEntry(
                            id=entry_id,
                            file=rel_path,
                            field="eval_var",
                            original=var_value,
                            status="untranslated",
                            context=f"Variable {var_name} — displayed inline via [emb exp=\"{var_name}\"] in dialogue",
                        ))
                continue

            # jname definitions — extract for translation
            jname_match = _JNAME_RE.search(stripped)
            if jname_match:
                jname = jname_match.group(1)
                if JAPANESE_RE.search(jname):
                    entry_id = f"{rel_path}/jname/{jname}"
                    if entry_id not in seen_jnames:
                        seen_jnames.add(entry_id)
                        entries.append(TranslationEntry(
                            id=entry_id,
                            file=rel_path,
                            field="jname",
                            original=jname,
                            status="untranslated",
                        ))
                # Don't return — line may also be a command, fall through

            # Choice buttons: [glink ... text="日本語" ...]
            glink_match = _GLINK_TEXT_RE.search(stripped)
            if glink_match:
                text = glink_match.group(1)
                if JAPANESE_RE.search(text):
                    entry_id = f"{rel_path}/choice/{text}"
                    if entry_id not in seen_choices:
                        seen_choices.add(entry_id)
                        context = "\n---\n".join(recent_context[-self.context_size:])
                        entries.append(TranslationEntry(
                            id=entry_id,
                            file=rel_path,
                            field="choice",
                            original=text,
                            status="untranslated",
                            context=f"[Speaker: {current_speaker}]\n{context}" if current_speaker else context,
                        ))
                continue

            # Dialog prompts: [dialog ... text="日本語" ...]
            dialog_match = _DIALOG_TEXT_RE.search(stripped)
            if dialog_match:
                text = dialog_match.group(1)
                if JAPANESE_RE.search(text):
                    entry_id = f"{rel_path}/choice/{text}"
                    if entry_id not in seen_choices:
                        seen_choices.add(entry_id)
                        entries.append(TranslationEntry(
                            id=entry_id,
                            file=rel_path,
                            field="choice",
                            original=text,
                            status="untranslated",
                        ))
                continue

            # Static ptext labels: [ptext ... text="日本語" ...]
            ptext_match = _PTEXT_TEXT_RE.search(stripped)
            if ptext_match:
                text = ptext_match.group(1)
                if JAPANESE_RE.search(text):
                    entry_id = f"{rel_path}/ptext/{text}"
                    if entry_id not in seen_choices:
                        seen_choices.add(entry_id)
                        entries.append(TranslationEntry(
                            id=entry_id,
                            file=rel_path,
                            field="ptext",
                            original=text,
                            status="untranslated",
                            context="On-screen label / menu text",
                        ))
                continue

            # Skip full-line commands — but NOT dialogue that starts with
            # an inline tag like [emb exp="f.mea"]Japanese text[p]
            if _COMMAND_LINE_RE.match(stripped):
                # Check if it starts with a known inline tag followed by text
                if _INLINE_TAG_RE.match(stripped):
                    # Strip leading inline tags — they're preserved on export
                    # from the backup line, so don't send them to the LLM
                    temp = stripped
                    while True:
                        m = _INLINE_TAG_RE.match(temp)
                        if m:
                            temp = temp[m.end():]
                        else:
                            break
                    temp = temp.strip()
                    if not JAPANESE_RE.search(temp):
                        continue
                    stripped = temp  # only the translatable text
                elif _TEXT_LEAD_RE.match(stripped):
                    # [delay speed=100]text[p]: kept whole, the tags travel
                    # as placeholders.  A line that also holds a tag we
                    # don't protect is left alone.
                    bare = TYRANO_CODE_RE.sub("", stripped)
                    if "[" in bare or not JAPANESE_RE.search(bare):
                        continue
                else:
                    continue

            # If we get here, it's a text/dialogue line
            if not JAPANESE_RE.search(stripped):
                continue

            # Build context
            speaker_hint = ""
            if current_speaker:
                speaker_hint = f"[Speaker: {current_speaker}]"

            context_parts = []
            if speaker_hint:
                context_parts.append(speaker_hint)
            if recent_context:
                context_parts.append(
                    "\n---\n".join(recent_context[-self.context_size:]))
            context = "\n".join(context_parts)

            entry = TranslationEntry(
                id=f"{rel_path}/line_{line_num}",
                file=rel_path,
                field="dialog",
                original=stripped,
                status="untranslated",
                context=context,
            )
            entries.append(entry)

            # Add to recent context for next entries
            display = stripped
            if current_speaker:
                display = f"{current_speaker}: {stripped}"
            recent_context.append(display)
            if len(recent_context) > self.context_size + 2:
                recent_context.pop(0)

        return entries

    @staticmethod
    def _apply_eval_var_replacements(
            line: str, var_map: dict[str, str]) -> str:
        """Replace JP string values in [eval] and [if/elsif] with translations.

        Handles both assignment (f.x = 'JP') and comparison (f.x == 'JP').
        Only replaces inside single-quoted strings to avoid touching code.
        """
        for jp_val, en_val in var_map.items():
            if jp_val in line:
                line = line.replace(f"'{jp_val}'",
                                    f"'{_js_single_quoted(en_val)}'")
        return line

    def _export_lang_js(self, project_dir: str,
                        entries: list[TranslationEntry]) -> int:
        """Write translated lang.js system strings back.

        Each value is replaced only while it still holds the entry's
        original; returns how many were not written because it changed.
        """
        lang_entries = {e.id.split("/")[-1]: (e.original, e.translation)
                        for e in entries
                        if e.file == "_system/lang.js"
                        and e.translation
                        and e.status in ("translated", "reviewed")}
        if not lang_entries:
            return 0
        changed = [0]

        for sub in _game_roots(project_dir):
            lang_path = os.path.join(sub, "tyrano", "lang.js")
            if not os.path.isfile(lang_path):
                continue
            # Backup
            backup = lang_path + ".bak"
            if not os.path.isfile(backup):
                import shutil
                shutil.copy2(lang_path, backup)

            # Read from the backup so re-export is idempotent
            text = Path(backup).read_text(encoding="utf-8")
            for key, (orig, trans) in lang_entries.items():
                # Replace "key":"old_value" with "key":"new_value"
                literal = json.dumps(trans, ensure_ascii=False)
                hits = {True: 0, False: 0}      # value is still the original?

                def _put(m, lit=literal, orig=orig, trans=trans, hits=hits):
                    value = _js_text(m.group(2))
                    same = orig in (value, m.group(2))
                    hits[same] += 1
                    if same and orig != value:
                        # A save from before escapes were decoded holds a
                        # line break as backslash + n, also in the English
                        lit = json.dumps(_js_text(trans) or trans,
                                         ensure_ascii=False)
                    return m.group(1) + lit if same else m.group(0)
                text = re.sub(
                    rf'((?:"{re.escape(key)}"|(?<![\w"]){re.escape(key)})'
                    r'\s*:\s*)' + _LANG_VALUE, _put, text)
                # A key can occur in two sections with different texts; only
                # when none of them matches did the game's text change
                if hits[False] and not hits[True] and trans != orig:
                    changed[0] += 1
            game_io.atomic_write_text(lang_path, text)
            break
        return changed[0]

    def _export_config_title(self, project_dir: str,
                             entries: list[TranslationEntry]) -> bool:
        """Write translated game title to Config.tjs.

        Returns True when it was NOT written because the title in the
        game is no longer the entry's original.
        """
        title_entry = None
        for e in entries:
            if e.id == "_system/Config.tjs/title" and e.translation and \
               e.status in ("translated", "reviewed"):
                title_entry = e
                break
        if not title_entry:
            return False

        # Find Config.tjs
        scenario_dir = self._find_scenario_dir(project_dir)
        if not scenario_dir:
            return False
        data_root = os.path.dirname(scenario_dir)
        config_path = os.path.join(data_root, "system", "Config.tjs")
        if not os.path.isfile(config_path):
            return False

        # Backup
        backup = config_path + ".bak"
        if not os.path.isfile(backup):
            import shutil
            shutil.copy2(config_path, backup)

        text = Path(backup).read_text(encoding="utf-8")
        current = _CONFIG_TITLE_RE.search(text)
        if current and current.group(1).strip() != title_entry.original:
            # Title changed since the project read it: keep the game's
            return title_entry.translation != title_entry.original
        title = " ".join(title_entry.translation.split())  # single line
        text = _CONFIG_TITLE_RE.sub(
            lambda _m: f";System.title={title}", text)
        # Also update projectID if present
        old_id_re = re.compile(r'^;projectID=(.+)$', re.MULTILINE)
        m = old_id_re.search(text)
        if m and JAPANESE_RE.search(m.group(1)):
            # Strip version suffix for projectID
            proj_title = re.sub(r'\s*ver?\s*[\d.]+\s*$', '',
                                title, flags=re.IGNORECASE)
            text = old_id_re.sub(lambda _m: f";projectID={proj_title}", text)
        game_io.atomic_write_text(config_path, text)
        return False

    def _extract_lang_js(self, game_root: str) -> list[TranslationEntry]:
        """Extract translatable strings from tyrano/lang.js."""
        entries = []
        for sub in _game_roots(game_root):
            lang_path = os.path.join(sub, "tyrano", "lang.js")
            if not os.path.isfile(lang_path):
                continue
            try:
                text = Path(lang_path).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            # Parse the word:{} section — key:"value" pairs
            # Match "key":"value" patterns where value contains Japanese
            seen = set()        # entry ids are made from the key
            for m in _LANG_ENTRY_RE.finditer(text):
                line_start = text.rfind("\n", 0, m.start()) + 1
                if text[line_start:m.start()].lstrip().startswith("//"):
                    continue        # commented out
                key, value = m.group(1) or m.group(2), _js_text(m.group(3))
                if value and key not in seen and JAPANESE_RE.search(value):
                    seen.add(key)
                    entries.append(TranslationEntry(
                        id=f"_system/lang.js/{key}",
                        file="_system/lang.js",
                        field="system_ui",
                        original=value,
                        status="untranslated",
                        context="TyranoScript system UI string",
                    ))
            break  # only process first found
        return entries

    def _extract_config_title(self, data_root: str) -> list[TranslationEntry]:
        """Extract game title from data/system/Config.tjs."""
        entries = []
        config_path = os.path.join(data_root, "system", "Config.tjs")
        if not os.path.isfile(config_path):
            return entries
        try:
            text = Path(config_path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return entries
        m = _CONFIG_TITLE_RE.search(text)
        if m and JAPANESE_RE.search(m.group(1)):
            entries.append(TranslationEntry(
                id="_system/Config.tjs/title",
                file="_system/Config.tjs",
                field="game_title",
                original=m.group(1).strip(),
                status="untranslated",
                context="Game window title bar",
            ))
        return entries

    # Tags that act as line terminators in TyranoScript —
    # if a dialogue line ends with one of these, no trailing space needed
    _LINE_TERM_RE = re.compile(
        r'\[(?:r|rr|p|l|cm)\]\s*$', re.IGNORECASE)

    # Fix unquoted [emb exp=f.xxx] -> [emb exp="f.xxx"]
    _EMB_UNQUOTED_RE = re.compile(
        r'\[emb\s+exp=(f\.\w+)\]', re.IGNORECASE)

    def _apply_dialogue_translation(self, original_line: str, translation: str) -> str:
        """Replace the text content of a dialogue line with its translation.

        Preserves leading whitespace and leading inline tags ([emb ...],
        [heart], etc.) from the original line.  Appends a trailing NBSP
        when the translation doesn't end with an inline break tag so that
        TyranoScript's line-concatenation doesn't fuse English words.
        """
        # Preserve original indentation
        indent = ""
        for ch in original_line:
            if ch in " \t":
                indent += ch
            else:
                break

        # Fix unquoted [emb exp=f.xxx] -> [emb exp="f.xxx"] in translation
        # (LLMs consistently strip the quotes from exp= attributes)
        clean_trans = self._EMB_UNQUOTED_RE.sub(
            r'[emb exp="\1"]', translation)

        # Extract leading inline tags from the ORIGINAL backup line
        content = original_line.strip()
        prefix = ""
        while True:
            m = _INLINE_TAG_RE.match(content)
            if m:
                prefix += m.group(0)
                content = content[m.end():]
            else:
                break

        if prefix:
            # Check which prefix [emb] expressions the translation already
            # contains (LLM may have repositioned them mid-sentence).
            # Only prepend tags that are truly missing from the translation.
            missing_prefix = ""
            for tag_m in re.finditer(r'\[emb\s+exp="([^"]+)"\]', prefix):
                expr = tag_m.group(1)  # e.g. "f.mea"
                # Check if this expression appears anywhere in translation
                if expr not in clean_trans:
                    missing_prefix += tag_m.group(0)

            # Also preserve non-emb leading tags (like [heart])
            for tag_m in re.finditer(
                    r'\[(?!emb\s)[^\]]+\]', prefix, re.IGNORECASE):
                tag = tag_m.group(0)
                if tag.lower() not in clean_trans.lower():
                    missing_prefix += tag

            # Strip any leading duplicates the LLM prepended
            if missing_prefix:
                # Only strip if translation starts with the same tags
                temp = clean_trans
                while True:
                    m = _INLINE_TAG_RE.match(temp)
                    if m:
                        tag_text = m.group(0)
                        # Check if this leading tag is already in our prefix
                        tag_expr = re.search(r'exp="?([^"\]]+)', tag_text)
                        if tag_expr and tag_expr.group(1) in prefix:
                            temp = temp[m.end():]
                        else:
                            break
                    else:
                        break
                if temp.lstrip():
                    clean_trans = temp.lstrip()

            clean_trans = missing_prefix + clean_trans

        # Append Unicode NBSP so consecutive lines don't fuse words
        trimmed = clean_trans.rstrip()
        if trimmed and not self._LINE_TERM_RE.search(trimmed):
            clean_trans = trimmed + "\u00A0"

        # A line that starts with one of these is a label, command, comment or
        # speaker to the engine and its text is lost ("*Pfft*").  A leading
        # "_" is TyranoScript's own way to say "this is text"; it isn't shown.
        return _ENGINE_LINE_RE.sub(r"\1_\2", indent + clean_trans)

    def get_game_title(self, project_dir: str) -> str:
        """Try to extract game title from Config.tjs or package.json."""
        # Try Config.tjs first (most reliable for TyranoScript)
        scenario_dir = self._find_scenario_dir(project_dir)
        if scenario_dir:
            config_path = os.path.join(
                os.path.dirname(scenario_dir), "system", "Config.tjs")
            if os.path.isfile(config_path):
                try:
                    text = Path(config_path).read_text(encoding="utf-8")
                    m = _CONFIG_TITLE_RE.search(text)
                    if m:
                        return m.group(1).strip()
                except (OSError, UnicodeDecodeError):
                    pass

        # Fallback to package.json
        for base in _game_roots(project_dir):
            pkg = os.path.join(base, "package.json")
            if os.path.isfile(pkg):
                try:
                    with open(pkg, "r", encoding="utf-8") as f:
                        data = json.load(f)
                    title = data.get("window", {}).get("title", "")
                    if title:
                        return title
                    title = data.get("name", "")
                    if title:
                        return title
                except Exception:
                    pass
        return ""

    # ── Word Wrap ─────────────────────────────────────────────

    @staticmethod
    def detect_line_budget(ks_contents: list[str]) -> int:
        """Derive English character budget from original JP line lengths.

        Scans all .ks file contents, splits dialogue on [r]/[p]/newlines,
        strips inline tags, and uses the 95th percentile of JP line lengths
        as the baseline (avoids outliers like HTML comments).  Since JP
        characters are full-width (~2x English), the budget is:

            english_budget = p95_jp_chars * 1.6

        Args:
            ks_contents: List of .ks file text contents (strings).

        Returns:
            English character budget per line (int).  Falls back to 55 if
            no dialogue is found (reasonable default for 800px window).
        """
        # Any [tag ...] or <!-- comment --> — strip for character counting
        tag_re = re.compile(r'\[[^\]]*\]|<!--.*?-->')
        # Split points: [r], [rr], [p], [l] and actual newlines
        split_re = re.compile(r'\[(?:r|rr|p|l)\]', re.IGNORECASE)

        lengths = []
        in_script = False

        for text in ks_contents:
            for line in text.splitlines():
                stripped = line.strip()
                if not stripped:
                    continue
                # Skip iscript blocks
                if _ISCRIPT_START.match(stripped):
                    in_script = True
                    continue
                if _ISCRIPT_END.match(stripped):
                    in_script = False
                    continue
                if in_script:
                    continue
                # Skip comments (both ; and HTML)
                if stripped.startswith(";") or stripped.startswith("<!--"):
                    continue
                if _SPEAKER_RE.match(stripped):
                    continue
                if _COMMAND_LINE_RE.match(stripped):
                    continue
                # Must contain Japanese to be dialogue
                if not JAPANESE_RE.search(stripped):
                    continue

                # Split on line break tags
                segments = split_re.split(stripped)
                for seg in segments:
                    clean = tag_re.sub("", seg).strip()
                    if clean and JAPANESE_RE.search(clean):
                        lengths.append(len(clean))

        if not lengths:
            return 55  # safe default

        # Use 95th percentile to avoid outliers
        lengths.sort()
        p95_idx = int(len(lengths) * 0.95)
        p95 = lengths[min(p95_idx, len(lengths) - 1)]

        return int(p95 * 1.6)

    @staticmethod
    def wordwrap_translation(text: str, budget: int) -> str:
        """Insert [r] line break tags into translated text at word boundaries.

        Args:
            text: English translated text (may already contain [r]/[p] tags).
            budget: Maximum characters per line before wrapping.

        Returns:
            Text with [r] tags inserted at word boundaries.
        """
        if not text or budget <= 0:
            return text

        # Tag pattern — preserve but don't count toward width
        tag_re = re.compile(r'\[[^\]]*\]')

        # If text already has [r] tags from the LLM, strip them first
        # (we'll re-wrap properly)
        has_p = "[p]" in text.lower()
        # Split on [p] to preserve paragraph boundaries
        paragraphs = re.split(r'\[p\]', text, flags=re.IGNORECASE)

        wrapped_parts = []
        for para_idx, para in enumerate(paragraphs):
            # Remove existing [r] tags — we'll re-insert them
            para = re.sub(r'\[r\]', ' ', para, flags=re.IGNORECASE)
            para = re.sub(r'\[rr\]', ' ', para, flags=re.IGNORECASE)
            # Collapse multiple spaces
            para = re.sub(r'  +', ' ', para).strip()

            if not para:
                wrapped_parts.append(para)
                continue

            # Split into words and tags
            tokens = tag_re.split(para)
            tags = tag_re.findall(para)

            # Rebuild with word wrapping
            result_lines = []
            current_line = ""
            current_width = 0

            # Interleave text chunks and tags
            all_pieces = []
            for i, chunk in enumerate(tokens):
                all_pieces.append(("text", chunk))
                if i < len(tags):
                    all_pieces.append(("tag", tags[i]))

            for piece_type, piece in all_pieces:
                if piece_type == "tag":
                    current_line += piece
                    continue

                words = piece.split(" ")
                for wi, word in enumerate(words):
                    if not word:
                        continue
                    word_len = len(word)
                    # Check if adding this word exceeds budget
                    needed = word_len + (1 if current_width > 0 else 0)
                    if current_width + needed > budget and current_width > 0:
                        result_lines.append(current_line.rstrip())
                        current_line = word
                        current_width = word_len
                    else:
                        if current_width > 0:
                            current_line += " "
                            current_width += 1
                        current_line += word
                        current_width += word_len

            if current_line.strip():
                result_lines.append(current_line.rstrip())

            wrapped_parts.append("[r]".join(result_lines))

        # Re-join with [p] tags
        if has_p and len(paragraphs) > 1:
            return "[p]".join(wrapped_parts)
        return wrapped_parts[0] if wrapped_parts else text
