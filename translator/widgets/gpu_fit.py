"""Popup warning when part of the local model runs on the CPU.

Ollama silently moves layers to the CPU when a model plus its context does
not fit in graphics memory. Translation still works, but far slower, and the
only sign is high CPU use. Every worker adds its own context, so the usual
cause is a Workers setting that is too high for the card.
"""

import logging
import time

from PyQt6.QtCore import QObject, Qt
from PyQt6.QtWidgets import QMessageBox

from .background_task import run_in_thread
from .translation_wizard import TranslationWizard

log = logging.getLogger(__name__)

RECHECK_S = 30   # during a batch, ask Ollama at most this often


def gpu_fit_message(model: str, cpu_percent: int, workers: int,
                    is_local: bool, running: bool) -> tuple[str, str]:
    """(title, text) of the warning, with the advice that fits the cause."""
    where = "your CPU" if is_local else "the Ollama server's CPU"
    if cpu_percent >= 100:
        title = "Model Is Not Using the GPU"
        share = f"All of this model is running on {where}"
    else:
        title = "Model Doesn't Fit on the GPU"
        share = f"{cpu_percent}% of this model is running on {where}"
    text = (f"{share}, not the graphics card:\n{model}\n\n"
            "Translation still works, but it will be much slower and use a "
            "lot of CPU.\n\nTo fix it:\n")
    steps = []
    last = ""
    if running:
        steps.append("Click Stop Translation. Finished lines are kept.")
    if not is_local:
        steps.append("On the server, lower OLLAMA_NUM_PARALLEL, free graphics "
                     "memory or use a smaller model, then restart Ollama.")
    elif workers > 1:
        steps.append(f"Open Settings, change Parallel workers from {workers} "
                     "to 1 and click Save. Each worker needs its own "
                     "graphics memory.")
        last = ("\n\nIf this warning comes back, close other apps that use "
                "the graphics card, or pick a smaller model.")
    else:
        steps.append("Close other apps that use the graphics card (games, "
                     "browsers, animated wallpapers), or pick a smaller model.")
        steps.append("Open Settings and click Save to load the model again.")
    if running:
        steps.append("Start the translation again.")
    return title, text + "\n".join(
        f"{i}. {step}" for i, step in enumerate(steps, 1)) + last


class GpuFitWatcher(QObject):
    """Checks where the model is loaded and warns once per setup."""

    def __init__(self, window):
        super().__init__(window)
        self._window = window
        self._checking = False
        self._last_check = None     # time.monotonic() of the last check
        self._warned = set()        # (model, workers) already warned about
        self.box = None             # the open warning, if any

    def on_entry_done(self, *_):
        """A batch is producing lines, so its model is loaded: check it."""
        if not self._window.engine.is_running:
            return
        if (self._last_check is not None
                and time.monotonic() - self._last_check < RECHECK_S):
            return
        self.check()

    def check(self):
        """Ask Ollama in the background; warn if a model is partly on the CPU."""
        client = self._window.client
        if self._checking or self._window._closing or client.is_cloud:
            return
        self._checking = True
        self._last_check = time.monotonic()
        workers = self._window.engine.num_workers
        models = list(dict.fromkeys(
            m for m in (client.model, client.polish_model) if m))

        def work():
            return [(m, client.model_cpu_percent(m)) for m in models]

        def on_done(results):
            self._checking = False
            for model, percent in results:
                # None = could not tell (not loaded, server busy): no warning
                if percent:
                    self._warn(model, percent, workers)

        def on_error(err):
            self._checking = False
            log.warning("GPU fit check failed: %s", err)

        run_in_thread(self._window, work, on_done=on_done, on_error=on_error)

    def _warn(self, model: str, percent: int, workers: int):
        window = self._window
        if (window._closing or window.client.is_cloud
                or self.box is not None or (model, workers) in self._warned):
            return
        self._warned.add((model, workers))
        log.warning("%d%% of %s is on the CPU (workers=%d)",
                    percent, model, workers)
        running = window.engine.is_running
        title, text = gpu_fit_message(
            model, percent, workers, window.client.is_local_server(), running)
        box = QMessageBox(window)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle(title)
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(text)
        if running:
            keep = box.addButton("OK, Keep Going", QMessageBox.ButtonRole.RejectRole)
            stop = box.addButton("Stop Translation",
                                 QMessageBox.ButtonRole.DestructiveRole)
            box.setDefaultButton(keep)
            box.setEscapeButton(keep)
            stop.clicked.connect(self._stop)
        box.finished.connect(self._on_closed)
        self.box = box
        box.open()   # not exec(): a running batch must carry on behind it

    def _stop(self):
        """Stop like the Stop button, or cancel the wizard when it runs the job
        (stopping only the engine would let it go on to its next step)."""
        window = self._window
        if window._wizard_active:
            for wizard in window.findChildren(TranslationWizard):
                if wizard.isVisible():
                    wizard.reject()
                    return
        if window.engine.is_running:   # may have finished meanwhile
            window._stop_translation()

    def _on_closed(self, _result):
        box, self.box = self.box, None
        if box is not None:
            box.deleteLater()
