"""Translation Wizard — one-click automated translation pipeline.

Shows after opening a project, offering Wizard (automated) or Manual mode.
Wizard chains: DB translate → Actor gender → Dialogue translate → Cleanup →
Retranslate broken → Word wrap → Export → Patch zip.
"""

import logging
import re
from enum import Enum, auto

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from . import theme

log = logging.getLogger(__name__)


class WizardStep(Enum):
    IDLE = auto()
    TRANSLATE_DB = auto()
    POLISH_DB = auto()           # polish DB names so glossary uses polished output
    TRANSLATE_DIALOGUE = auto()
    POLISH_DIALOGUE = auto()     # polish dialogue with the secondary model
    CLEANUP = auto()
    RETRANSLATE = auto()
    WORD_WRAP = auto()
    EXPORT = auto()
    PATCH_ZIP = auto()
    DONE = auto()


class TranslationWizard(QDialog):
    """Wizard dialog for automated translation pipeline."""

    def __init__(self, main_window, parent=None):
        super().__init__(parent or main_window)
        self.mw = main_window
        self.setWindowTitle("Translation Wizard")
        self.setMinimumWidth(520)
        self.setMinimumHeight(420)
        self._current_step = WizardStep.IDLE
        self._entries_done = 0
        self._entries_total = 0
        self._cancelled = False
        self._model_worker = None
        self._build_ui()
        self._update_state()

    # ── UI ──────────────────────────────────────────────────────────

    def _add_buttons_notice(self, layout):
        """'Buttons detected' line: text drawn into images isn't in the
        dialogue, so the wizard can't translate it; Redraw Buttons can."""
        from ..button_redraw import describe_detected, detect_buttons
        from ..image_translator import ImageTranslator
        project = self.mw.project
        path = project.project_path if project else ""
        img_dir = ImageTranslator.find_img_dir(path) if path else None
        found = detect_buttons(img_dir) if img_dir else []
        self.buttons_found = found
        if not found:
            return
        row = QHBoxLayout()
        note = QLabel("<b>Buttons detected:</b> " + describe_detected(found)
                      + ". The wizard doesn't change images; use Redraw Buttons.")
        note.setWordWrap(True)
        row.addWidget(note, 1)
        btn = QPushButton("Redraw Buttons…")
        btn.clicked.connect(self.mw._redraw_buttons)
        row.addWidget(btn)
        layout.addLayout(row)

    def _build_ui(self):
        layout = QVBoxLayout(self)

        # Header
        project = self.mw.project
        total = project.total if project else 0
        translated = project.translated_count if project else 0
        remaining = total - translated

        header = QLabel(f"<b>{total}</b> entries total, "
                        f"<b>{translated}</b> translated, "
                        f"<b>{remaining}</b> remaining")
        header.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(header)

        if translated > 0 and remaining > 0:
            note = QLabel("<i>Resuming — only untranslated entries will be processed.</i>")
            note.setAlignment(Qt.AlignmentFlag.AlignCenter)
            note.setWordWrap(True)
            layout.addWidget(note)

        self._add_buttons_notice(layout)

        layout.addSpacing(10)

        # Model selector
        model_row = QHBoxLayout()
        model_row.addWidget(QLabel("Model:"))
        self.model_combo = QComboBox()
        self.model_combo.setMinimumWidth(280)
        model_row.addWidget(self.model_combo)

        refresh_btn = QPushButton("Refresh")
        refresh_btn.clicked.connect(self._refresh_models)
        model_row.addWidget(refresh_btn)

        model_row.addStretch()
        layout.addLayout(model_row)

        self.model_status = QLabel("")
        self.model_status.setStyleSheet("font-size: 8pt;")
        layout.addWidget(self.model_status)

        layout.addSpacing(10)

        # Pass mode: single-pass (fast) or dual-pass (translate with one model,
        # polish with another — like a video editor's two-pass encoding).
        mode_group = QGroupBox("Translation Mode")
        mode_layout = QVBoxLayout(mode_group)

        self.rb_single = QRadioButton("Single-pass — translate with one model (fast, default)")
        self.rb_dual = QRadioButton("Dual-pass — translate fast, then polish with a different model (best quality)")
        self.rb_single.setChecked(True)
        mode_btns = QButtonGroup(self)
        mode_btns.addButton(self.rb_single)
        mode_btns.addButton(self.rb_dual)
        mode_layout.addWidget(self.rb_single)
        mode_layout.addWidget(self.rb_dual)

        # Dual-pass model picker — hidden when single-pass is selected
        self.dual_widget = QWidget()
        dual_form = QHBoxLayout(self.dual_widget)
        dual_form.setContentsMargins(20, 0, 0, 0)
        dual_form.addWidget(QLabel("Translate model:"))
        self.dual_translate_combo = QComboBox()
        self.dual_translate_combo.setMinimumWidth(180)
        dual_form.addWidget(self.dual_translate_combo)
        dual_form.addSpacing(15)
        dual_form.addWidget(QLabel("Polish model:"))
        self.dual_polish_combo = QComboBox()
        self.dual_polish_combo.setMinimumWidth(180)
        dual_form.addWidget(self.dual_polish_combo)
        dual_form.addStretch()
        self.dual_widget.setVisible(False)
        mode_layout.addWidget(self.dual_widget)

        self.rb_single.toggled.connect(
            lambda checked: self.dual_widget.setVisible(not checked))
        layout.addWidget(mode_group)
        layout.addSpacing(10)

        # Steps group
        steps_group = QGroupBox("Translation Pipeline")
        steps_layout = QVBoxLayout(steps_group)

        # Get engine capabilities from handler
        handler = self.mw.handler
        has_db_split = handler.has_db_split
        has_wordwrap = handler.has_wordwrap
        has_patch_zip = handler.has_patch_zip

        self.cb_db = QCheckBox("1. Translate database (names, items, skills, terms)")
        self.cb_dialogue = QCheckBox("2. Translate dialogue and events")
        self.cb_cleanup = QCheckBox("3. Clean up artifacts (spacing, codes, capitalization)")
        self.cb_fix_caps = QCheckBox("    Fix mid-sentence capitalization (aggressive)")
        self.cb_fix_caps.setToolTip("Lowercase words wrongly capitalized mid-sentence in dialogue.\nSkips names, glossary terms, and sentence starts.")
        self.cb_fix_caps.setChecked(False)
        self.cb_retranslate = QCheckBox("4. Retranslate broken entries")
        self.cb_wordwrap = QCheckBox("5. Apply word wrap")
        self.ww_spin = QSpinBox()
        self.ww_spin.setRange(0, 200)
        self.ww_spin.setSpecialValueText("Auto")
        self.ww_spin.setToolTip("Characters per line (0 = auto-detect)")
        self.ww_spin.setFixedWidth(80)
        self.cb_export = QCheckBox("6. Export translations to game files")
        self.cb_patch = QCheckBox("7. Create translation patch zip")

        # Smart defaults
        entries = project.entries if project else []
        db_label = ("character names" if handler.db_is_names else "database")
        if handler.db_is_names:
            self.cb_db.setText("1. Translate character names (you check them first)")

        if has_db_split:
            # RPG Maker MV/MZ, VX Ace, RM2K: separate DB and dialogue steps
            db_entries = [e for e in entries if e.file in handler.db_files]
            dialogue_entries = [e for e in entries if e.file not in handler.db_files]
            has_db_untranslated = any(e.status == "untranslated" for e in db_entries)
            has_dialogue_untranslated = any(e.status == "untranslated" for e in dialogue_entries)

            self.cb_db.setChecked(has_db_untranslated)
            if not db_entries:
                self.cb_db.setText(f"1. Translate {db_label} (none found)")
                self.cb_db.setEnabled(False)
            elif not has_db_untranslated:
                self.cb_db.setText(f"1. Translate {db_label} (all done)")
            self.cb_dialogue.setChecked(has_dialogue_untranslated)
            if not dialogue_entries:
                self.cb_dialogue.setText("2. Translate dialogue (no dialogue entries)")
                self.cb_dialogue.setEnabled(False)
            elif not has_dialogue_untranslated:
                self.cb_dialogue.setText("2. Translate dialogue (all done)")

            if not has_db_untranslated and not has_dialogue_untranslated:
                self.cb_retranslate.setChecked(False)
            else:
                self.cb_retranslate.setChecked(True)
        else:
            # TyranoScript, SRPG Studio: single translate-all step, no DB split
            has_untranslated = any(e.status == "untranslated" for e in entries)
            self.cb_db.setVisible(False)
            self.cb_dialogue.setText("1. Translate all entries")
            self.cb_dialogue.setChecked(has_untranslated)
            if not has_untranslated:
                self.cb_dialogue.setText("1. Translate all entries (all done)")
            self.cb_retranslate.setChecked(has_untranslated)

        # Engine-specific labels from handler
        export_label = handler.get_export_label()
        if export_label:
            self.cb_export.setText(export_label)

        # Word wrap — set spinner value from plugin analyzer
        plugin_analyzer = getattr(self.mw, 'plugin_analyzer', None)
        if has_wordwrap:
            if plugin_analyzer:
                manual = getattr(plugin_analyzer, '_manual_chars_per_line', 0)
                self.ww_spin.setValue(manual)
                if manual == 0:
                    auto_val = getattr(plugin_analyzer, 'chars_per_line', 50)
                    self.ww_spin.setSuffix(f" (auto: {auto_val})")
            self.cb_wordwrap.setChecked(True)
        else:
            self.cb_wordwrap.setVisible(False)
            self.ww_spin.setVisible(False)

        # Patch zip
        if not has_patch_zip:
            self.cb_patch.setVisible(False)
        else:
            self.cb_patch.setChecked(False)

        self.cb_cleanup.setChecked(True)
        self.cb_export.setChecked(True)

        all_cbs = [self.cb_db, self.cb_dialogue, self.cb_cleanup,
                    self.cb_retranslate, self.cb_wordwrap, self.cb_export,
                    self.cb_patch]
        for cb in all_cbs:
            if cb is self.cb_wordwrap:
                # Word wrap row: checkbox + chars/line spinner
                ww_row = QHBoxLayout()
                ww_row.addWidget(cb)
                ww_row.addWidget(QLabel("chars/line:"))
                ww_row.addWidget(self.ww_spin)
                ww_row.addStretch()
                steps_layout.addLayout(ww_row)
            else:
                steps_layout.addWidget(cb)
            # Add caps fix checkbox right after cleanup
            if cb is self.cb_cleanup:
                steps_layout.addWidget(self.cb_fix_caps)

        # Renumber visible steps dynamically
        step_num = 1
        for cb in all_cbs:
            if cb.isVisible():
                txt = re.sub(r'^\d+\.\s*', '', cb.text())
                cb.setText(f'{step_num}. {txt}')
                step_num += 1

        layout.addWidget(steps_group)

        # Progress area (hidden until running)
        self.progress_widget = QWidget()
        prog_layout = QVBoxLayout(self.progress_widget)
        prog_layout.setContentsMargins(0, 0, 0, 0)

        self.step_label = QLabel("Ready")
        self.step_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.step_label.setStyleSheet(theme.heading_css())
        prog_layout.addWidget(self.step_label)

        self.progress_bar = QProgressBar()
        self.progress_bar.setTextVisible(True)
        prog_layout.addWidget(self.progress_bar)

        self.detail_label = QLabel("")
        self.detail_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.detail_label.setWordWrap(True)
        prog_layout.addWidget(self.detail_label)

        self.progress_widget.setVisible(False)
        layout.addWidget(self.progress_widget)

        layout.addStretch()

        # Buttons
        self.button_box = QDialogButtonBox()
        self.start_btn = self.button_box.addButton(
            "Start Translation", QDialogButtonBox.ButtonRole.AcceptRole)
        self.start_btn.setDefault(True)
        theme.make_primary(self.start_btn)
        self.cancel_btn = self.button_box.addButton(
            QDialogButtonBox.StandardButton.Cancel)

        self.start_btn.clicked.connect(self._on_start)
        self.cancel_btn.clicked.connect(self._on_cancel)

        layout.addWidget(self.button_box)

        # Populate models (async — needs every combo above to exist)
        self._populate_models()

    def _populate_models(self):
        """Fetch the model list on a worker thread, then fill the dropdowns."""
        if self._model_worker is not None and self._model_worker.isRunning():
            return
        from .settings_dialog import _CallWorker
        self.model_status.setText("Fetching models...")
        self.model_status.setStyleSheet("font-size: 8pt;")
        self._model_worker = _CallWorker(self.mw.client.list_models, parent=self)
        self._model_worker.done.connect(self._apply_models)
        self._model_worker.start()

    def _apply_models(self, models):
        """Populate the model dropdowns from a fetched model list."""
        models = list(models or [])
        current_model = self.mw.client.model or ""

        self.model_combo.blockSignals(True)
        self.model_combo.clear()
        if models:
            self.model_combo.addItems(sorted(models))
            self.model_status.setText(f"{len(models)} model(s) available")
            self.model_status.setStyleSheet(
                f"font-size: 8pt; color: {theme.c('ok')};")
        else:
            self.model_status.setText("No models found — is Ollama running?")
            self.model_status.setStyleSheet(
                f"font-size: 8pt; color: {theme.c('error')};")

        if current_model:
            if current_model not in models:
                self.model_combo.addItem(current_model)
            self.model_combo.setCurrentText(current_model)
        self.model_combo.blockSignals(False)

        # Mirror the same model list into the dual-pass dropdowns
        for combo in (self.dual_translate_combo, self.dual_polish_combo):
            combo.blockSignals(True)
            combo.clear()
            if models:
                combo.addItems(sorted(models))
            if current_model and current_model not in models:
                combo.addItem(current_model)
            combo.blockSignals(False)
        # Sensible defaults: translate=fast (current), polish=Sugoi if seen
        if current_model:
            self.dual_translate_combo.setCurrentText(current_model)
        sugoi = next((m for m in models if "sugoi" in m.lower()), None)
        if sugoi:
            self.dual_polish_combo.setCurrentText(sugoi)
        elif current_model:
            self.dual_polish_combo.setCurrentText(current_model)

    def _refresh_models(self):
        """Re-fetch models from Ollama."""
        self._populate_models()

    def _update_state(self):
        """Update button states based on current step."""
        running = self._current_step not in (WizardStep.IDLE, WizardStep.DONE)
        self.start_btn.setEnabled(not running)
        self.cancel_btn.setText("Stop" if running else "Cancel")

    # ── Step execution ──────────────────────────────────────────────

    def _on_start(self):
        """Begin the wizard pipeline."""
        # Apply selected model
        selected_model = self.model_combo.currentText().strip()
        if selected_model:
            self.mw.client.model = selected_model

        self._current_step = WizardStep.IDLE
        self._cancelled = False
        self.progress_widget.setVisible(True)
        self._update_state()

        # Disable all checkboxes and model selector while running
        self.model_combo.setEnabled(False)
        for cb in [self.cb_db, self.cb_dialogue, self.cb_cleanup,
                    self.cb_retranslate, self.cb_wordwrap, self.cb_export,
                    self.cb_patch]:
            cb.setEnabled(False)

        # Apply dual-pass model selection if requested
        if self.rb_dual.isChecked():
            translate_model = self.dual_translate_combo.currentText().strip()
            polish_model = self.dual_polish_combo.currentText().strip()
            if translate_model:
                self.mw.client.model = translate_model
            if polish_model and polish_model != translate_model:
                self.mw.client.polish_model = polish_model
            else:
                self.mw.client.polish_model = None
        else:
            # Single-pass: clear any leftover polish_model
            self.mw.client.polish_model = None

        # Build step queue from checked boxes
        # Dual-pass: polish only dialogue — DB polish is skipped because the
        # anime/VN-flavored polish prompt risks adding flavor to short item
        # and character names ("Iron Sword" → "Steely Iron Sword"), which
        # would corrupt the glossary instead of improving it.
        dual = self.rb_dual.isChecked() and self.mw.client.polish_model
        self._steps = []
        if self.cb_db.isChecked():
            self._steps.append(WizardStep.TRANSLATE_DB)
        if self.cb_dialogue.isChecked():
            self._steps.append(WizardStep.TRANSLATE_DIALOGUE)
            if dual:
                self._steps.append(WizardStep.POLISH_DIALOGUE)
        if self.cb_cleanup.isChecked():
            self._steps.append(WizardStep.CLEANUP)
        if self.cb_retranslate.isChecked():
            self._steps.append(WizardStep.RETRANSLATE)
        if self.cb_wordwrap.isChecked():
            self._steps.append(WizardStep.WORD_WRAP)
        if self.cb_export.isChecked():
            self._steps.append(WizardStep.EXPORT)
        if self.cb_patch.isChecked():
            self._steps.append(WizardStep.PATCH_ZIP)

        self._step_index = 0
        # Incomplete / failed export and patch results, shown by _finish()
        # (the step label is overwritten as the wizard moves on)
        self._problems: list[str] = []

        # Connect to batch engine signals for live progress
        self._connect_signals()

        # Start first step
        self._run_next_step()

    def _connect_signals(self):
        """Connect to main window's batch engine signals."""
        self.mw.engine.finished.connect(self._on_batch_step_finished)
        self.mw.engine.progress.connect(self._on_progress)

    def _disconnect_signals(self):
        """Disconnect wizard signals from batch engine."""
        for sig, slot in [
            (self.mw.engine.finished, self._on_batch_step_finished),
            (self.mw.engine.progress, self._on_progress),
        ]:
            try:
                sig.disconnect(slot)
            except (TypeError, RuntimeError):
                pass

    def _on_progress(self, done: int, total: int, text: str = ""):
        """Live progress update from batch engine."""
        if not getattr(self.mw, '_wizard_active', False):
            return
        self._entries_done = done
        self._entries_total = total
        if total > 0:
            self.progress_bar.setRange(0, total)
            self.progress_bar.setValue(done)
            pct = int(done / total * 100)
            step = self._current_step
            if step == WizardStep.TRANSLATE_DB:
                self.detail_label.setText(f"Database: {done}/{total} ({pct}%)")
            elif step == WizardStep.TRANSLATE_DIALOGUE:
                lbl = "Translating" if not self.mw.handler.has_db_split else "Dialogue"
                self.detail_label.setText(f"{lbl}: {done}/{total} ({pct}%)")
            elif step == WizardStep.RETRANSLATE:
                self.detail_label.setText(f"Fixing: {done}/{total} ({pct}%)")
            elif step == WizardStep.POLISH_DB:
                self.detail_label.setText(f"Polishing DB: {done}/{total} ({pct}%)")
            elif step == WizardStep.POLISH_DIALOGUE:
                self.detail_label.setText(f"Polishing dialogue: {done}/{total} ({pct}%)")

    def _run_next_step(self):
        """Execute the next step in the pipeline."""
        if self._cancelled:
            return
        if self._step_index >= len(self._steps):
            self._finish()
            return

        step = self._steps[self._step_index]
        self._current_step = step
        self._update_state()

        step_num = self._step_index + 1
        total_steps = len(self._steps)

        if step == WizardStep.TRANSLATE_DB:
            self.step_label.setText(
                f"Step {step_num}/{total_steps}: Translating "
                + ("names..." if self.mw.handler.db_is_names else "database..."))
            self.progress_bar.setRange(0, 0)  # indeterminate until first progress
            self.detail_label.setText(
                "Character names..." if self.mw.handler.db_is_names
                else "Names, items, skills, enemies, terms...")
            self.mw._wizard_active = True
            self.mw._batch_all_chained = False
            QTimer.singleShot(200, lambda: self._start_batch_step("db"))

        elif step == WizardStep.TRANSLATE_DIALOGUE:
            no_db_split = not self.mw.handler.has_db_split
            if no_db_split:
                self.step_label.setText(
                    f"Step {step_num}/{total_steps}: Translating all entries...")
                self.progress_bar.setRange(0, 0)
                self.detail_label.setText("Translating names, dialogue, descriptions...")
                self.mw._wizard_active = True
                QTimer.singleShot(200, lambda: self._start_batch_step("all"))
            else:
                self.step_label.setText(
                    f"Step {step_num}/{total_steps}: Translating dialogue...")
                self.progress_bar.setRange(0, 0)
                self.detail_label.setText("Building glossary from the names, then translating...")
                # Backfill glossary from DB translations
                self.mw._backfill_db_glossary()
                self.mw._rebuild_glossary()
                self.mw._wizard_active = True
                QTimer.singleShot(200, lambda: self._start_batch_step("dialogue"))

        elif step == WizardStep.POLISH_DB:
            self.step_label.setText(
                f"Step {step_num}/{total_steps}: Polishing database (quality model)...")
            self.progress_bar.setRange(0, 0)
            polish_name = self.mw.client.polish_model or "polish model"
            self.detail_label.setText(
                f"Refining database names with {polish_name} for glossary...")
            self.mw._wizard_active = True
            QTimer.singleShot(200, self._start_polish_db)

        elif step == WizardStep.POLISH_DIALOGUE:
            self.step_label.setText(
                f"Step {step_num}/{total_steps}: Polishing dialogue (quality model)...")
            self.progress_bar.setRange(0, 0)
            polish_name = self.mw.client.polish_model or "polish model"
            self.detail_label.setText(
                f"Refining dialogue tone and fluency with {polish_name}...")
            self.mw._wizard_active = True
            QTimer.singleShot(200, self._start_polish_dialogue)

        elif step == WizardStep.CLEANUP:
            self.step_label.setText(
                f"Step {step_num}/{total_steps}: Cleaning up translations...")
            self.progress_bar.setRange(0, 0)
            self.detail_label.setText("Fixing artifacts, spacing, codes, capitalization...")
            QTimer.singleShot(200, self._run_cleanup)

        elif step == WizardStep.RETRANSLATE:
            untranslated = sum(1 for e in self.mw.project.entries
                               if e.status == "untranslated")
            if untranslated == 0:
                self.step_label.setText(
                    f"Step {step_num}/{total_steps}: Retranslate broken entries")
                self.detail_label.setText("No broken entries — skipping.")
                self.progress_bar.setRange(0, 1)
                self.progress_bar.setValue(1)
                self._step_index += 1
                QTimer.singleShot(500, self._run_next_step)
                return
            self.step_label.setText(
                f"Step {step_num}/{total_steps}: Retranslating {untranslated} broken entries...")
            self.progress_bar.setRange(0, 0)
            self.detail_label.setText(f"{untranslated} entries need retranslation...")
            self.mw._wizard_active = True
            QTimer.singleShot(200, lambda: self._start_batch_step("all"))

        elif step == WizardStep.WORD_WRAP:
            self.step_label.setText(
                f"Step {step_num}/{total_steps}: Applying word wrap...")
            self.progress_bar.setRange(0, 0)
            self.detail_label.setText("Wrapping text to fit message windows...")
            QTimer.singleShot(200, self._run_wordwrap)

        elif step == WizardStep.EXPORT:
            self.step_label.setText(
                f"Step {step_num}/{total_steps}: Exporting to game...")
            self.progress_bar.setRange(0, 0)
            self.detail_label.setText("Writing translations to game files...")
            QTimer.singleShot(200, self._run_export)

        elif step == WizardStep.PATCH_ZIP:
            self.step_label.setText(
                f"Step {step_num}/{total_steps}: Creating patch zip...")
            self.progress_bar.setRange(0, 0)
            self.detail_label.setText("Packaging translation patch...")
            QTimer.singleShot(200, self._run_patch_zip)

    def _start_batch_step(self, mode: str):
        """Start a batch and advance if nothing to translate."""
        if self._cancelled:
            return
        log.info("Wizard: starting batch step mode=%s", mode)
        started = self.mw._start_batch(mode=mode)
        log.info("Wizard: _start_batch returned %s", started)
        if not started:
            # Nothing to translate — skip to next step
            self.mw._wizard_active = False
            self.detail_label.setText("Nothing to translate — skipping.")
            self.progress_bar.setRange(0, 1)
            self.progress_bar.setValue(1)
            self._step_index += 1
            QTimer.singleShot(500, self._run_next_step)

    def _start_polish_db(self):
        """Polish DB entries (dual-pass mode) before dialogue translate."""
        if self._cancelled:
            return
        handler = self.mw.handler
        if not handler.has_db_split:
            # No DB split — nothing distinct to polish here
            self._step_index += 1
            self.mw._wizard_active = False
            QTimer.singleShot(200, self._run_next_step)
            return
        to_polish = [e for e in self.mw.project.entries
                     if e.file in handler.db_files
                     and e.status == "translated"
                     and e.translation and e.translation.strip()]
        if not to_polish:
            self.detail_label.setText("Nothing to polish — skipping.")
            self.progress_bar.setRange(0, 1)
            self.progress_bar.setValue(1)
            self.mw._wizard_active = False
            self._step_index += 1
            QTimer.singleShot(500, self._run_next_step)
            return
        self.mw.queue_panel.load_queue(to_polish)
        self.mw.tabs.setCurrentWidget(self.mw.queue_panel)
        self.mw.engine.polish_batch(to_polish)

    def _start_polish_dialogue(self):
        """Polish dialogue (or all entries on engines without DB split)."""
        if self._cancelled:
            return
        handler = self.mw.handler
        entries = self.mw.project.entries
        if handler.has_db_split:
            to_polish = [e for e in entries
                         if e.file not in handler.db_files
                         and e.status == "translated"
                         and e.translation and e.translation.strip()]
        else:
            to_polish = [e for e in entries
                         if e.status == "translated"
                         and e.translation and e.translation.strip()]
        if not to_polish:
            self.detail_label.setText("Nothing to polish — skipping.")
            self.progress_bar.setRange(0, 1)
            self.progress_bar.setValue(1)
            self.mw._wizard_active = False
            self._step_index += 1
            QTimer.singleShot(500, self._run_next_step)
            return
        self.mw.queue_panel.load_queue(to_polish)
        self.mw.tabs.setCurrentWidget(self.mw.queue_panel)
        self.mw.engine.polish_batch(to_polish)

    def _on_batch_step_finished(self):
        """Called when a batch translate step finishes."""
        if self._cancelled:
            return
        log.info("Wizard: _on_batch_step_finished called, _wizard_active=%s, step=%s",
                 getattr(self.mw, '_wizard_active', None), self._current_step)
        if not getattr(self.mw, '_wizard_active', False):
            return
        self.mw._wizard_active = False

        self.progress_bar.setRange(0, 1)
        self.progress_bar.setValue(1)

        step = self._current_step
        if step == WizardStep.TRANSLATE_DB:
            db_count = sum(1 for e in self.mw.project.entries
                           if e.file in self.mw.handler.db_files
                           and e.status in ("translated", "reviewed"))
            self.detail_label.setText(f"Done — {db_count} names and terms translated.")
            self.mw._check_names()
        elif step == WizardStep.TRANSLATE_DIALOGUE:
            total_translated = self.mw.project.translated_count
            self.detail_label.setText(
                f"Done — {total_translated}/{self.mw.project.total} total entries translated.")
        elif step == WizardStep.POLISH_DB:
            self.detail_label.setText("Database polish complete — glossary refreshed.")
            # Refresh glossary from polished DB names so dialogue uses them
            self.mw._backfill_db_glossary()
            self.mw._rebuild_glossary()
            self.mw._autosave()
        elif step == WizardStep.POLISH_DIALOGUE:
            self.detail_label.setText("Dialogue polish complete.")
            self.mw._autosave()
        elif step == WizardStep.RETRANSLATE:
            # Re-run post-processing on the freshly retranslated entries
            from ..post_processor import run_post_processing
            result = run_post_processing(self.mw.project.entries,
                                        glossary=self.mw.project.glossary,
                                        project_type=self.mw._project_type,
                                        target_language=self.mw.client.target_language)
            self.mw._autosave()
            parts = ["Retranslation complete"]
            if result.total_entries_fixed:
                parts.append(str(result))
            if result.retranslate_ids:
                parts.append(f"{len(result.retranslate_ids)} still broken")
            self.detail_label.setText(" — ".join(parts) + ".")

        self._step_index += 1
        QTimer.singleShot(500, self._run_next_step)

    def _run_cleanup(self):
        """Run post-processing cleanup (synchronous)."""
        if self._cancelled:
            return
        from ..post_processor import run_post_processing

        codes_fixed = self.mw._restore_missing_codes()
        result = run_post_processing(self.mw.project.entries,
                                     glossary=self.mw.project.glossary,
                                     project_type=self.mw._project_type,
                                     target_language=self.mw.client.target_language,
                                     fix_capitals=self.cb_fix_caps.isChecked())

        # Quote/contraction cleanup
        quotes_fixed = 0
        for entry in self.mw.project.entries:
            if not entry.translation or entry.status != "translated":
                continue  # reviewed entries are never changed automatically
            original_text = entry.translation
            if self.mw._JP_SPEECH_BRACKETS & set(entry.original):
                t = entry.translation
                first = t.find('"')
                last = t.rfind('"')
                if first != -1 and last > first:
                    entry.translation = t[:first] + t[first + 1:last] + t[last + 1:]
            entry.translation = self.mw._CONTRACTION_RE.sub(r"\1\2\3", entry.translation)
            if entry.translation != original_text:
                quotes_fixed += 1

        self.mw.trans_table.refresh()
        self.mw.file_tree.refresh_stats(self.mw.project)
        self.mw._autosave()

        self.progress_bar.setRange(0, 1)
        self.progress_bar.setValue(1)

        parts = []
        if result.total_entries_fixed:
            parts.append(str(result))
        if codes_fixed:
            parts.append(f"{codes_fixed} codes restored")
        if quotes_fixed:
            parts.append(f"{quotes_fixed} quotes fixed")
        retrans = len(result.retranslate_ids)
        if retrans:
            parts.append(f"{retrans} flagged for retranslation")
        self.detail_label.setText(
            "Done — " + (", ".join(parts) if parts else "no issues found."))

        self._step_index += 1
        QTimer.singleShot(500, self._run_next_step)

    def _run_wordwrap(self):
        """Apply word wrap (synchronous)."""
        if self._cancelled:
            return
        # Apply the wizard's chars/line setting to the plugin analyzer
        manual = self.ww_spin.value()
        analyzer = getattr(self.mw, 'plugin_analyzer', None)
        if analyzer:
            analyzer._manual_chars_per_line = manual
            if manual > 0:
                analyzer.chars_per_line = manual

        ptype = getattr(self.mw, '_project_type', '')

        if ptype == 'srpgstudio':
            count = 0
            for entry in self.mw.project.entries:
                if not entry.translation or entry.status not in ("translated", "reviewed"):
                    continue
                if entry.field != "dialogue":
                    continue
                wrapped = self.mw._wordwrap_srpg_text(entry.translation, 50)
                if wrapped != entry.translation:
                    entry.translation = wrapped
                    count += 1
        else:
            from ..text_processor import TextProcessor

            analyzer = self.mw.plugin_analyzer
            processor = TextProcessor(analyzer)
            count = 0
            for entry in self.mw.project.entries:
                if not entry.translation or entry.status not in ("translated", "reviewed"):
                    continue
                if "dialog" not in entry.field and "scroll" not in entry.field:
                    continue
                new_text = processor.process_entry(entry.original, entry.translation)
                if new_text != entry.translation:
                    entry.translation = new_text
                    count += 1

        self.mw.trans_table.refresh()
        self.mw._autosave()

        self.progress_bar.setRange(0, 1)
        self.progress_bar.setValue(1)
        self.detail_label.setText(
            f"Done — {count} entries wrapped." if count else "Done — no wrapping needed.")

        self._step_index += 1
        QTimer.singleShot(500, self._run_next_step)

    def _run_export(self):
        """Export translations to game files."""
        if self._cancelled:
            return
        try:
            translated = [e for e in self.mw.project.entries
                          if e.status in ("translated", "reviewed") and e.translation]

            if not translated:
                self.detail_label.setText("No translated entries to export.")
                self.progress_bar.setRange(0, 1)
                self.progress_bar.setValue(1)
                self._step_index += 1
                QTimer.singleShot(500, self._run_next_step)
                return

            project_path = self.mw.project.project_path
            handler = self.mw.handler

            # Strip WordWrap tags for MV/MZ if no plugin and not injecting.
            # Strip on copies so the project's translations keep their tags.
            to_export = translated
            if handler.has_plugin_system:
                import copy
                inject_ww = getattr(self.mw, '_inject_wordwrap', False)
                has_plugin = (self.mw.plugin_analyzer.has_wordwrap_plugin
                              if self.mw.plugin_analyzer else False)
                if not has_plugin and not inject_ww:
                    to_export = []
                    for e in translated:
                        if e.translation and re.search(
                                r'<WordWrap>', e.translation, flags=re.IGNORECASE):
                            e = copy.copy(e)
                            e.translation = re.sub(
                                r'<WordWrap>', '', e.translation, flags=re.IGNORECASE)
                        to_export.append(e)

            from ..game_io import PartialExportError, export_advice
            partial = None
            try:
                handler.save_project(project_path, to_export)
            except PartialExportError as exc:
                # Most files were written: finish the post-export steps,
                # but never report this as a complete export.
                partial = exc
            notes = list(getattr(handler.parser, "last_export_notes",
                                 None) or [])

            # MV/MZ-specific: inject word wrap plugin + disable splash
            if handler.has_plugin_system:
                inject_ww = getattr(self.mw, '_inject_wordwrap', False)
                if inject_ww:
                    chars = getattr(self.mw, '_chars_per_line', 0)
                    handler.parser.inject_wordwrap_plugin(project_path, max_chars=chars)

                disable_splash = getattr(self.mw, '_disable_splash', False)
                if disable_splash:
                    handler.parser.disable_splash_plugin(project_path)
                # Warning only: the wizard never changes plugin settings
                # the user wasn't asked about (Export to Game offers a fix)
                check = getattr(handler.parser, "yep_word_wrap_space_off",
                                None)
                if check and check(project_path):
                    notes.append(handler.parser.YEP_WRAP_SPACE_WARNING)
                # our post-export plugins.js / gamefont.css are recorded
                notes += handler.parser.note_own_files(project_path)

            # RM2K/2K3: auto-copy EasyRPG Player
            easyrpg_note = ""
            if handler.key == "rpgmaker_2k":
                easyrpg_note = self.mw._ensure_easyrpg_player(project_path)

            self.mw._autosave()
            self.progress_bar.setRange(0, 1)
            self.progress_bar.setValue(1)
            if partial is not None:
                msg = "Export INCOMPLETE — see the summary at the end."
                self._problems.append(
                    f"Export Incomplete:\n{partial}\n\n"
                    + export_advice(partial))
            else:
                msg = f"Done — {len(translated)} entries exported to game."
            if notes:
                self._problems.append("\n\n".join(notes))
            if easyrpg_note:
                msg += f"\n{easyrpg_note}"
            self.detail_label.setText(msg)

        except Exception as exc:
            log.exception("Export failed in wizard")
            self.progress_bar.setRange(0, 1)
            self.progress_bar.setValue(1)
            self.detail_label.setText(f"Export failed: {exc}")
            self._problems.append(f"Export failed: {exc}")

        self._step_index += 1
        QTimer.singleShot(500, self._run_next_step)

    def _run_patch_zip(self):
        """Create a translation patch zip."""
        if self._cancelled:
            return
        try:
            import os

            # SRPG Studio / VX Ace don't support patch zip (binary archives)
            if not self.mw.handler.has_patch_zip:
                self.detail_label.setText("Patch zip not available for this engine.")
                self.progress_bar.setRange(0, 1)
                self.progress_bar.setValue(1)
                self._step_index += 1
                QTimer.singleShot(500, self._run_next_step)
                return

            from ..rpgmaker_mv import RPGMakerMVParser

            parser = RPGMakerMVParser()
            project_path = self.mw.project.project_path
            translated = [e for e in self.mw.project.entries
                          if e.status in ("translated", "reviewed") and e.translation]

            if not translated:
                self.detail_label.setText("No translated entries for patch.")
                self.progress_bar.setRange(0, 1)
                self.progress_bar.setValue(1)
                self._step_index += 1
                QTimer.singleShot(500, self._run_next_step)
                return

            folder_name = os.path.basename(project_path)
            zip_path = os.path.join(
                os.path.dirname(project_path),
                f"{folder_name} - Translation Patch.zip",
            )
            from ..game_io import PartialExportError, export_advice
            try:
                parser.export_patch_zip(project_path, translated, zip_path)
                done = f"Done — patch saved to {zip_path}"
            except PartialExportError as partial:
                done = (f"Patch saved to {zip_path}, but INCOMPLETE — see "
                        f"the summary at the end.")
                self._problems.append(
                    f"Install package INCOMPLETE ({zip_path}):\n{partial}"
                    f"\n\n{export_advice(partial)}")

            self.progress_bar.setRange(0, 1)
            self.progress_bar.setValue(1)
            self.detail_label.setText(done)

        except Exception as exc:
            log.exception("Patch zip failed in wizard")
            self.progress_bar.setRange(0, 1)
            self.progress_bar.setValue(1)
            self.detail_label.setText(f"Patch zip failed: {exc}")
            self._problems.append(f"Patch zip failed: {exc}")

        self._step_index += 1
        QTimer.singleShot(500, self._run_next_step)

    def _finish(self):
        """All steps complete."""
        self._current_step = WizardStep.DONE
        self._disconnect_signals()
        self.mw._wizard_active = False
        self._update_state()

        problems = list(getattr(self, "_problems", []))
        if problems:
            self.step_label.setText("Finished — with problems (see below)")
            self.step_label.setStyleSheet(
                theme.heading_css() + f" color: {theme.c('warn')};")
        else:
            self.step_label.setText("Translation complete!")
            self.step_label.setStyleSheet(
                theme.heading_css() + f" color: {theme.c('ok')};")
        self.progress_bar.setRange(0, 1)
        self.progress_bar.setValue(1)

        total = self.mw.project.total
        translated = self.mw.project.translated_count
        remaining = total - translated

        parts = [f"{translated}/{total} translated"]
        if remaining:
            parts.append(f"{remaining} remaining")
        summary = " | ".join(parts)
        found = None
        if getattr(self, "buttons_found", None):
            # Checked again: buttons redrawn meanwhile no longer count
            from ..button_redraw import describe_detected, detect_buttons
            from ..image_translator import ImageTranslator
            img_dir = ImageTranslator.find_img_dir(self.mw.project.project_path or "")
            found = detect_buttons(img_dir) if img_dir else []
        if found:
            summary += ("\n\nNext: " + describe_detected(found)
                        + ". Translate > Redraw Buttons makes English ones.")
        if problems:
            summary += "\n\n" + "\n\n".join(problems)
        self.detail_label.setText(summary)
        if problems:
            QMessageBox.warning(self, "Wizard Finished With Problems",
                                "\n\n".join(problems))

        self.mw.trans_table.refresh()
        self.mw.file_tree.refresh_stats(self.mw.project)
        self.mw.event_viewer.refresh_stats()

        self.start_btn.setText("Close")
        self.start_btn.setEnabled(True)
        self.start_btn.clicked.disconnect()
        self.start_btn.clicked.connect(self.accept)
        self.cancel_btn.setVisible(False)

    def _on_cancel(self):
        """Cancel or close the wizard."""
        if self._current_step not in (WizardStep.IDLE, WizardStep.DONE):
            # Pending QTimer.singleShot steps check this flag and bail out
            self._cancelled = True
            self.mw.engine.cancel()
            self._disconnect_signals()
            self.mw._wizard_active = False
            self._current_step = WizardStep.DONE
            self._update_state()
            self.step_label.setText("Stopped")
            self.detail_label.setText("Translation stopped. Progress has been saved.")
            self.mw._autosave()
            self.start_btn.setText("Close")
            self.start_btn.setEnabled(True)
            self.start_btn.clicked.disconnect()
            self.start_btn.clicked.connect(self.accept)
            self.cancel_btn.setVisible(False)
        else:
            self.reject()

    def reject(self):
        """Esc / window close: stop a running pipeline instead of hiding it."""
        if self._current_step not in (WizardStep.IDLE, WizardStep.DONE):
            self._on_cancel()
            return
        super().reject()

    def done(self, result):
        """Wait for the model-list thread before the dialog goes away."""
        worker = self._model_worker
        if worker is not None and worker.isRunning():
            try:
                worker.done.disconnect()
            except TypeError:
                pass
            worker.wait()
        super().done(result)


class WizardChoiceDialog(QDialog):
    """Simple dialog: Wizard mode or Manual mode?"""

    WIZARD = 1
    MANUAL = 2

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Translation Mode")
        self.setMinimumWidth(420)
        self.choice = self.MANUAL

        layout = QVBoxLayout(self)

        label = QLabel("How would you like to translate this game?")
        label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        label.setStyleSheet("font-size: 12pt; font-weight: bold; margin: 10px;")
        layout.addWidget(label)

        layout.addSpacing(10)

        wizard_btn = self._make_option(
            "Translation Wizard",
            "Automated pipeline — translates, cleans up, and exports\n"
            "in one click. Recommended for most users.",
            self.WIZARD,
        )
        layout.addWidget(wizard_btn)

        layout.addSpacing(8)

        manual_btn = self._make_option(
            "Manual Mode",
            "Full control — use menus to translate step by step.\n"
            "For experienced users or targeted re-translations.",
            self.MANUAL,
        )
        layout.addWidget(manual_btn)

        layout.addStretch()

    def _make_option(self, title: str, description: str, choice: int) -> QWidget:
        """Create a clickable option card."""
        btn = QPushButton()
        btn.setMinimumHeight(70)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        accent = theme.qcolor("accent")
        btn.setStyleSheet(f"""
            QPushButton {{
                text-align: left;
                padding: 12px 16px;
                border: 2px solid {theme.c('border_strong')};
                border-radius: 8px;
                font-size: 10pt;
            }}
            QPushButton:hover, QPushButton:focus {{
                border-color: {theme.c('accent')};
                background-color: rgba({accent.red()}, {accent.green()},
                                       {accent.blue()}, 25);
            }}
        """)
        btn.setText(f"{title}\n{description}")
        btn.clicked.connect(lambda: self._select(choice))
        return btn

    def _select(self, choice: int):
        self.choice = choice
        self.accept()
