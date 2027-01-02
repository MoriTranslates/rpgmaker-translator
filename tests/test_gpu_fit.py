"""The popup that warns when part of the local model runs on the CPU."""

import time

import pytest
import requests

from translator import ai_client
from translator.ai_client import AIClient
from translator.widgets import gpu_fit
from translator.widgets.gpu_fit import gpu_fit_message

SUGOI = "hf.co/mradermacher/Sugoi-14B-Ultra-HF-i1-GGUF:i1-IQ4_XS"


class _Resp:
    def __init__(self, body, status=200):
        self.body, self.status_code = body, status

    def json(self):
        if isinstance(self.body, Exception):
            raise self.body
        return self.body


def _client(monkeypatch, body, status=200):
    monkeypatch.setattr(ai_client.requests, "get",
                        lambda *a, **k: _Resp(body, status))
    client = AIClient()
    client.provider = "Ollama (Local)"
    return client


def _ps(**fields):
    return {"models": [{"name": SUGOI, **fields}]}


# ── Reading Ollama's answer ─────────────────────────────────────────

@pytest.mark.parametrize("size, vram, expected", [
    (9446149324, 9446149324, 0),      # real reply: fully on the GPU
    (13_000, 10_400, 20),
    (13_000, 0, 100),                 # no usable GPU
    (100_000, 99_900, 0),             # a rounding crumb is not worth a popup
    (100, 120, 0),                    # more than all of it
])
def test_cpu_percent(monkeypatch, size, vram, expected):
    client = _client(monkeypatch, _ps(size=size, size_vram=vram))
    assert client.model_cpu_percent(SUGOI) == expected


@pytest.mark.parametrize("body, status", [
    ({"models": []}, 200),
    ({"models": None}, 200),
    ({}, 200),
    ([], 200),
    ({"models": ["x", None]}, 200),
    (_ps(), 200),                              # sizes missing
    (_ps(size=0, size_vram=0), 200),
    (_ps(size="13", size_vram="10"), 200),
    (_ps(size=100), 200),                      # size_vram missing is not "0"
    (_ps(size=100, size_vram=10), 500),
    (ValueError("not json"), 200),
])
def test_unclear_answer_is_unknown_not_cpu(monkeypatch, body, status):
    assert _client(monkeypatch, body, status).model_cpu_percent(SUGOI) is None


def test_server_down_is_unknown(monkeypatch):
    client = _client(monkeypatch, {})

    def down(*a, **k):
        raise requests.ConnectionError("down")
    monkeypatch.setattr(ai_client.requests, "get", down)
    assert client.model_cpu_percent(SUGOI) is None


def test_other_models_are_ignored_and_latest_tag_matches(monkeypatch):
    client = _client(monkeypatch, {"models": [
        {"name": "other:7b", "size": 100, "size_vram": 0},
        {"name": "Mine:latest", "size": 100, "size_vram": 70}]})
    assert client.model_cpu_percent("mine") == 30
    assert client.model_cpu_percent("mine:7b") is None


def test_cloud_never_asks(monkeypatch):
    client = _client(monkeypatch, _ps(size=100, size_vram=0))
    client.provider = "OpenAI"
    assert client.model_cpu_percent(SUGOI) is None


# ── Wording ─────────────────────────────────────────────────────────

def test_message_names_the_worker_setting():
    title, text = gpu_fit_message(SUGOI, 20, 3, True, True)
    assert "GPU" in title
    assert "20%" in text and SUGOI in text
    assert "Parallel workers from 3 to 1 and click Save" in text
    assert "1. Click Stop Translation" in text


def test_message_with_one_worker_does_not_blame_workers():
    text = gpu_fit_message(SUGOI, 8, 1, True, False)[1]
    assert "workers" not in text and "Stop Translation" not in text
    assert "smaller model" in text


def test_message_for_remote_server_and_no_gpu():
    title, text = gpu_fit_message(SUGOI, 100, 3, False, False)
    assert "Not Using" in title
    assert "server" in text and "your CPU" not in text


# ── The popup in the real window ────────────────────────────────────

@pytest.fixture
def win(qapp, monkeypatch):
    from qt_helpers import dispose_main_window
    from translator.widgets import main_window as mw
    window = mw.MainWindow()
    window.client.provider = "Ollama (Local)"
    window.client.base_url = "http://localhost:11434"
    window.client.model = SUGOI
    window.client.polish_model = None
    window.engine.num_workers = 3
    yield window
    dispose_main_window(window)


def _settle(qapp, watcher):
    deadline = time.monotonic() + 5
    while watcher._checking and time.monotonic() < deadline:
        qapp.processEvents()
        time.sleep(0.005)
    assert not watcher._checking


def _answers(monkeypatch, win, percent):
    calls = []
    monkeypatch.setattr(win.client, "model_cpu_percent",
                        lambda m: (calls.append(m), percent)[1])
    return calls


def _running(monkeypatch, win, value=True):
    monkeypatch.setattr(type(win.engine), "is_running",
                        property(lambda self: value))


def test_popup_once_per_setup(qapp, win, monkeypatch):
    _answers(monkeypatch, win, 20)
    watcher = win._gpu_fit
    watcher.check()
    _settle(qapp, watcher)
    assert watcher.box is not None and watcher.box.isVisible()
    assert "20%" in watcher.box.text()
    watcher.box.accept()
    assert watcher.box is None

    watcher.check()                     # same setup: no nagging
    _settle(qapp, watcher)
    assert watcher.box is None

    win.engine.num_workers = 1          # changed but still too big: say so
    watcher.check()
    _settle(qapp, watcher)
    assert watcher.box is not None
    watcher.box.accept()


@pytest.mark.parametrize("percent", [0, None])
def test_no_popup_when_on_gpu_or_unknown(qapp, win, monkeypatch, percent):
    calls = _answers(monkeypatch, win, percent)
    win._gpu_fit.check()
    _settle(qapp, win._gpu_fit)
    assert calls == [SUGOI] and win._gpu_fit.box is None


def test_failed_check_does_not_block_later_ones(qapp, win, monkeypatch):
    def boom(_m):
        raise RuntimeError("x")
    monkeypatch.setattr(win.client, "model_cpu_percent", boom)
    win._gpu_fit.check()
    _settle(qapp, win._gpu_fit)
    _answers(monkeypatch, win, 20)
    win._gpu_fit.check()
    _settle(qapp, win._gpu_fit)
    assert win._gpu_fit.box is not None
    win._gpu_fit.box.accept()


def test_batch_lines_trigger_a_throttled_check(qapp, win, monkeypatch):
    calls = _answers(monkeypatch, win, 0)
    win.engine.entry_done.emit("a", "b")
    assert calls == [] and not win._gpu_fit._checking    # no batch running
    _running(monkeypatch, win)
    for _ in range(3):
        win.engine.entry_done.emit("a", "b")
        _settle(qapp, win._gpu_fit)
    assert calls == [SUGOI]
    win._gpu_fit._last_check -= gpu_fit.RECHECK_S + 1
    win.engine.entry_done.emit("a", "b")
    _settle(qapp, win._gpu_fit)
    assert calls == [SUGOI, SUGOI]
    _running(monkeypatch, win, False)


def _popup_while_running(qapp, win, monkeypatch):
    _answers(monkeypatch, win, 20)
    _running(monkeypatch, win)
    stops = []
    monkeypatch.setattr(win, "_stop_translation", lambda: stops.append(1))
    win.engine.entry_done.emit("a", "b")
    _settle(qapp, win._gpu_fit)
    box = win._gpu_fit.box
    return box, {b.text().replace("&", ""): b for b in box.buttons()}, stops


def test_keep_going_and_escape_leave_the_batch_alone(qapp, win, monkeypatch):
    box, buttons, stops = _popup_while_running(qapp, win, monkeypatch)
    assert set(buttons) == {"OK, Keep Going", "Stop Translation"}
    assert box.defaultButton() is buttons["OK, Keep Going"]
    assert box.escapeButton() is buttons["OK, Keep Going"]
    buttons["OK, Keep Going"].click()
    assert stops == [] and win._gpu_fit.box is None
    _running(monkeypatch, win, False)


@pytest.mark.parametrize("still_running", [True, False])
def test_stop_button(qapp, win, monkeypatch, still_running):
    _box, buttons, stops = _popup_while_running(qapp, win, monkeypatch)
    _running(monkeypatch, win, still_running)
    buttons["Stop Translation"].click()
    assert stops == ([1] if still_running else [])
    assert win._gpu_fit.box is None
    _running(monkeypatch, win, False)


def test_stop_cancels_the_wizard_when_it_runs_the_job(qapp, win, monkeypatch):
    from translator.widgets import translation_wizard as tw

    class Wizard(tw.TranslationWizard):
        def __init__(self, parent):
            tw.QDialog.__init__(self, parent)
            self.rejected_by_popup = 0

        def reject(self):
            self.rejected_by_popup += 1

        def done(self, result):
            tw.QDialog.done(self, result)

    wizard = Wizard(win)
    wizard.show()
    win._wizard_active = True
    _box, buttons, stops = _popup_while_running(qapp, win, monkeypatch)
    buttons["Stop Translation"].click()
    assert wizard.rejected_by_popup == 1 and stops == []
    win._wizard_active = False
    wizard.hide()
    _running(monkeypatch, win, False)


def test_popup_outside_a_batch_only_has_ok(qapp, win, monkeypatch):
    _answers(monkeypatch, win, 20)
    win._gpu_fit.check()
    _settle(qapp, win._gpu_fit)
    assert [b.text().replace("&", "") for b in win._gpu_fit.box.buttons()] == ["OK"]
    win._gpu_fit.box.accept()


def test_polish_model_is_checked_too(qapp, win, monkeypatch):
    win.client.polish_model = "polish:9b"
    calls = _answers(monkeypatch, win, 0)
    win._gpu_fit.check()
    _settle(qapp, win._gpu_fit)
    assert calls == [SUGOI, "polish:9b"]


@pytest.mark.parametrize("loaded", [True, False])
def test_check_runs_after_the_model_loads(qapp, win, monkeypatch, loaded):
    checks = []
    monkeypatch.setattr(win.client, "unload_models", lambda: 0)
    monkeypatch.setattr(win.client, "preload_model", lambda: loaded)
    monkeypatch.setattr(win._gpu_fit, "check", lambda: checks.append(1))
    win._preload_model()
    from translator.widgets.background_task import running_count
    deadline = time.monotonic() + 5
    while (running_count() or (loaded and not checks)) \
            and time.monotonic() < deadline:
        qapp.processEvents()
        time.sleep(0.005)
    qapp.processEvents()
    assert checks == ([1] if loaded else [])


def test_no_popup_while_closing_or_on_cloud(qapp, win, monkeypatch):
    calls = _answers(monkeypatch, win, 20)
    win.client.provider = "OpenAI"
    win._gpu_fit.check()
    win.client.provider = "Ollama (Local)"
    win._closing = True
    win._gpu_fit.check()
    win._gpu_fit._warn(SUGOI, 20, 3)
    assert calls == [] and win._gpu_fit.box is None
