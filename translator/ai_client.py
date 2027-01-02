"""AI translation client — supports Ollama (local) and cloud APIs (OpenAI, Gemini, DeepSeek, Anthropic)."""

import json
import logging
import os
import re
import subprocess
import threading
import time

import requests

from . import CONTROL_CODE_RE, TYRANO_CODE_RE, JAPANESE_RE
from . import ollama_procs
from .renpy import RENPY_INTERP_RE, RENPY_TAG_RE
# Translation prompts live in prompts.py (one shared core for every
# engine/model); re-exported here for the modules and tests that import them.
from .prompts import (  # noqa: F401
    ACE_SYSTEM_PROMPT, CROWD_SYSTEM_PROMPT, DAZEDMTL_FULL_PROMPT,
    DAZEDMTL_SIMPLE_PROMPT, MZ_SYSTEM_PROMPT, PROMPT_PRESETS, RENPY_SYSTEM_PROMPT,
    RM2K_SYSTEM_PROMPT, SRPG_SYSTEM_PROMPT, SUGOI_SYSTEM_PROMPT, SYSTEM_PROMPT,
    TYRANO_SYSTEM_PROMPT, WOLFRPG_SYSTEM_PROMPT, _PROMPT_REGISTRY,
    batch_instructions, build_system_prompt, is_sugoi_model, migrate_saved_prompt,
)
from . import prompts  # noqa: F401
from . import output_checks, speakers
from .output_checks import is_builtin_glossary_pair, ruby_to_base

# Hides the console window of child processes on Windows; the flag doesn't
# exist elsewhere (0 = no flags).
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

log = logging.getLogger(__name__)

# Japanese bracket pairs → English equivalents
_JP_BRACKETS = {
    '\u300c': '"', '\u300d': '"',   # 「 」 → " " (speech quotes)
    '\u300e': '"', '\u300f': '"',   # 『 』 → " " (emphasis quotes)
    '\u3010': '[', '\u3011': ']',   # 【 】 → [ ]
    '\uff08': '(', '\uff09': ')',   # （ ） → ( )
    '\u226a': '<<', '\u226b': '>>', # ≪ ≫ → << >> (double angle quotes)
}


_VN_ENGINES = output_checks.VN_ENGINES


class ServerUnreachable(ConnectionError):
    """The LLM server could not be reached (connection refused/reset, timeout).

    Only this (and raw requests ConnectionError/Timeout) counts toward the
    engine's server-down detection — other ConnectionErrors (bad model name,
    auth failure, HTTP 500) are per-request failures.
    """


class RateLimited(ConnectionError):
    """The provider returned HTTP 429 — caller should back off and retry."""


class FatalProviderError(ConnectionError):
    """An error that can never succeed on retry (missing model, bad API key).

    The engine stops the whole run once instead of grinding through every
    remaining line.
    """


class ModelNotFound(FatalProviderError):
    """The server does not have the requested model."""


class InvalidApiKey(FatalProviderError):
    """The cloud provider rejected the API key."""


class OutOfCredits(FatalProviderError):
    """The provider wants payment (HTTP 402): no credit left on the account."""


class DailyQuotaExceeded(FatalProviderError):
    """HTTP 429 whose body says a per-day quota is used up (free tiers).

    Backing off for a minute can't help; the run stops once instead of
    halving and retrying for hours.
    """


class RequestCancelled(ConnectionError):
    """The user pressed Stop: the request was not sent, or its reply was
    abandoned. Not a failure: the line stays untranslated, is not reported
    as an error and does not count toward server-down detection.
    """


# Cloud providers answer or fail well inside this; a 30-line batch used to
# wait 17 minutes. Local Ollama keeps the long timeouts (slow CPUs).
CLOUD_MAX_TIMEOUT_S = 300

# "free-models-per-day" (OpenRouter), "...PerDayPerProject..." (Gemini quotaId)
_DAILY_QUOTA_RE = re.compile(r"per[\s_-]?day", re.IGNORECASE)


def _error_text(exc) -> str:
    """An API error's text, message and JSON body as one string."""
    parts = [str(exc), str(getattr(exc, "message", "") or "")]
    body = getattr(exc, "body", None)
    if body is not None:
        try:
            parts.append(json.dumps(body, default=str))
        except (TypeError, ValueError):
            parts.append(str(body))
    return "\n".join(parts)


def _is_daily_quota(exc) -> bool:
    """True only when a 429's text or body clearly names a per-day quota."""
    return bool(_DAILY_QUOTA_RE.search(_error_text(exc)))


def _has_error_code(node, code: str, depth: int = 0) -> bool:
    """True if a JSON error body carries ``code`` as its "code" or "type"."""
    if depth > 4:
        return False
    if isinstance(node, dict):
        if code in (node.get("code"), node.get("type")):
            return True
        return any(_has_error_code(v, code, depth + 1)
                   for v in node.values() if isinstance(v, (dict, list)))
    if isinstance(node, list):
        return any(_has_error_code(v, code, depth + 1) for v in node)
    return False


def _is_insufficient_quota(exc) -> bool:
    """OpenAI's "no prepaid credit left" 429 (code/type insufficient_quota).

    Matched on the error code, not the wording: Gemini's free-tier quota
    429 uses the same "exceeded your current quota" text but is a timed cap.
    """
    if "insufficient_quota" in (getattr(exc, "code", None),
                                getattr(exc, "type", None)):
        return True
    return _has_error_code(getattr(exc, "body", None), "insufficient_quota")


# Anthropic answers HTTP 400 with this when the account has no credit.
_LOW_CREDIT_RE = re.compile(r"credit balance is too low", re.IGNORECASE)


# OpenRouter :free models are refused when the account's privacy settings
# exclude every provider that serves them.
_DATA_POLICY_RE = re.compile(r"no endpoints found matching your data policy",
                             re.IGNORECASE)
# Wording that clearly says "this model doesn't exist / you can't use it".
# Deliberately narrow: anything else stays a per-request error.
_MODEL_ERROR_RE = re.compile(
    r"no endpoints found for\b"
    r"|model_not_found"
    r"|\bnot_found_error\b[^\n]{0,40}?\bmodel\b"   # Anthropic: "model: <id>"
    r"|not a valid model"
    r"|\b(?:invalid|unknown) model\b"
    r"|\bno such model\b"
    r"|\bmodels?\b[^\n]{0,120}?\b(?:not found|does not exist)"
    r"|\b(?:do|does)(?:n't| not) have access to (?:the |this )?model\b",
    re.IGNORECASE)
# A 400 about the request itself (too long, bad JSON, unsupported option)
# can succeed with a smaller batch: never treat it as a missing model.
_PER_REQUEST_RE = re.compile(r"context|token|length|payload|parameter",
                             re.IGNORECASE)


def _model_error_message(status, text: str, provider: str, model: str) -> str | None:
    """Message for a fatal model/access error, or None if it isn't one."""
    if status not in (400, 403, 404):
        return None
    if _DATA_POLICY_RE.search(text):
        return (f"{provider} has no provider for '{model}' that your privacy "
                "settings allow (common with :free models). Check "
                "openrouter.ai/settings/privacy, or pick another model.")
    if _PER_REQUEST_RE.search(text) or not _MODEL_ERROR_RE.search(text):
        return None
    detail = text.splitlines()[0][:200] if text else ""
    return (f"{provider} can't use model '{model}' (not found, or no access): "
            f"{detail}. Pick another model in Settings.")


# OpenRouter model variants, from openrouter.ai/docs/guides/routing/model-variants
# (checked 2026-11-06). Any other ":suffix" is dropped silently by OpenRouter,
# which can serve the paid model instead of the free one.
_OPENROUTER_VARIANTS = frozenset({
    "free", "batch", "thinking", "extended",
    "nitro", "floor", "exacto", "online",
})


def _openrouter_model_typo(model: str) -> bool:
    """True if an OpenRouter model id has stray characters or an unknown
    ``:variant`` (variants are case-sensitive: ":Free" is not ":free")."""
    if model != model.strip() or not model[-1].isalnum():
        return True
    tail = model.rsplit("/", 1)[-1]
    if ":" in tail:
        return tail.rsplit(":", 1)[1] not in _OPENROUTER_VARIANTS
    return False


# Gemini block reasons / finish reasons (also passed through by OpenRouter).
_BLOCK_TOKEN_RE = re.compile(
    r"\b(PROHIBITED_CONTENT|BLOCKLIST|SPII|IMAGE_SAFETY|SAFETY|RECITATION)\b")
_BLOCKED_WORD_RE = re.compile(r"\bblock(?:ed|_?reason)?\b", re.IGNORECASE)
# native_finish_reason values that are normal endings, not a filter reason
_NORMAL_FINISH = frozenset({"stop", "length", "content_filter", "end_turn",
                            "max_tokens", "tool_calls", "eos",
                            "finish_reason_unspecified"})


def _as_data(obj, depth: int = 0):
    """SDK object / namespace -> plain dicts and lists (extra fields kept)."""
    if depth > 8:
        return None
    if obj is None or isinstance(obj, (str, int, float, bool)):
        return obj
    if isinstance(obj, dict):
        return {str(k): _as_data(v, depth + 1) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_as_data(v, depth + 1) for v in obj]
    dump = getattr(obj, "model_dump", None)
    if callable(dump):
        try:
            return _as_data(dump(), depth + 1)
        except Exception:  # noqa: BLE001 -- only used to word a message
            pass  # fall through to vars(); a reason we can't read is "not given"
    try:
        return _as_data(vars(obj), depth + 1)
    except TypeError:
        return None


def _block_reasons(obj) -> list[str]:
    """Why a provider's filter blocked a reply, from any known field.

    Looks for block_reason / blockReason (Gemini prompt feedback),
    native_finish_reason (OpenRouter) and safety ratings marked blocked.
    """
    found: list[str] = []

    def add(val):
        val = str(val).strip()
        if val.upper().startswith("HARM_CATEGORY_"):
            val = val[len("HARM_CATEGORY_"):]
        if val and val not in found:
            found.append(val)

    def walk(node):
        if isinstance(node, list):
            for v in node:
                walk(v)
            return
        if not isinstance(node, dict):
            return
        for k, v in node.items():
            kl = k.lower()
            if kl in ("block_reason", "blockreason") and isinstance(v, str):
                add(v)
            elif kl == "native_finish_reason" and isinstance(v, str):
                if v.lower() not in _NORMAL_FINISH:
                    add(v)
            elif kl in ("safety_ratings", "safetyratings") and isinstance(v, list):
                for r in v:
                    if isinstance(r, dict) and r.get("blocked") and r.get("category"):
                        add(r["category"])
            else:
                walk(v)

    walk(_as_data(obj))
    return found


def _blocked_message(provider: str, reasons: list[str]) -> str:
    why = ", ".join(reasons) if reasons else "reason not given"
    return f"Blocked by {provider}'s content filter: {why}"


class ContentBlocked(ValueError):
    """The provider's content filter blocked this request (no usable reply).

    A per-request failure: the batch halves and falls back to single lines,
    and a blocked single line is reported on that entry.
    """


class ReplyTruncated(ValueError):
    """The reply stopped at the length limit, so it is cut off mid-text.

    Never saved as a translation: a batch halves and falls back to single
    lines, a single line is reported as failed.
    """


# Regex to strip Qwen3 thinking blocks (<think>...</think>) that waste
# tokens and slow down inference.  These appear when the model's internal
# chain-of-thought mode is enabled (Qwen3 default).
_THINK_RE = re.compile(r'<think>.*?</think>\s*', re.DOTALL)
# Unclosed <think> (response truncated mid-reasoning) — drop everything after it
_THINK_UNCLOSED_RE = re.compile(r'<think>.*', re.DOTALL)

# Regex to strip translator notes/commentary the LLM sometimes appends.
# Matches common patterns at the end of the output.  Bare "Note:" lines are
# NOT stripped — they can be legitimate dialogue ("Note: the door is locked").
_NOTE_LABELS = r"(?:Translation [Nn]ote|Translator'?s? [Nn]ote|TL [Nn]ote)s?"
# A ---/*** separator line only counts as a note marker when the text after
# it is labelled as a note.  A bare separator is often a real scene break
# (the source may use ━━━, ＊＊＊, ═══ ... which the LLM renders as ---), and
# stripping everything after it silently deleted the rest of the line.
_NOTE_AFTER_SEP = (r'\s*[(\[*]?\s*(?:Note|Notes|' + _NOTE_LABELS
                   + r'|Commentary|Explanation|Literally|Lit\.)\b')
_NOTE_SEPARATOR_PATTERNS = (
    r'\n\s*(?:[-—–]{2,}|\*{2,})\s*\n(?=' + _NOTE_AFTER_SEP + r').*'
)
_NOTE_LABEL_PATTERNS = (
    r'\n\s*(?:' + _NOTE_LABELS + r'|Commentary|Explanation)\s*[:：].*'
    r'|\n\s*\((?:Note|Notes|' + _NOTE_LABELS + r')\s*[:：].*?\)\s*$'
    r'|\n\s*\[(?:Note|Notes|' + _NOTE_LABELS + r')\s*[:：].*?\]\s*$'
    r'|\n\s*\*(?:Note|Notes|' + _NOTE_LABELS + r')\s*[:：].*?\*\s*$'
)
_NOTE_STRIP_RE = re.compile(
    r'(?:' + _NOTE_SEPARATOR_PATTERNS + r'|' + _NOTE_LABEL_PATTERNS + r')',
    re.DOTALL | re.IGNORECASE,
)
# Only labelled notes are stripped by regex; a bare separator is handled
# in _strip_notes (kept whenever the source has its own separator line).
_NOTE_STRIP_NO_SEP_RE = _NOTE_STRIP_RE
# A bare ---/*** line in the output (see _strip_notes for when it counts)
_BARE_SEP_LINE_RE = re.compile(r'\n\s*(?:[-—–]{2,}|\*{2,})\s*\n')
# A line in the source made only of dash-like / asterisk characters
_SOURCE_SEP_LINE_RE = re.compile(
    r'^\s*(?:[-—–―─━═＝=－‐ー~～・]{2,}|[*＊※★☆◆◇■□]{2,})\s*$',
    re.MULTILINE)

# LLM-mangled placeholder variants: <<CODE1>>, [CODE1], « CODE 1 », «CODE1>> ...
_PLACEHOLDER_NORMALIZE_RE = re.compile(
    r'(?:«|<<|\[)\s*CODE\s*(\d+)\s*(?:»|>>|\])')
_PLACEHOLDER_RE = re.compile(r'«CODE\d+»')

# Looser rewrites small models produce: "CODE1", 'Code1', {CODE1}, bare
# CODE1, curly quotes. "CODE" must be glued to its digits, so "the CODE is"
# or "code 1234" in real text never counts.
_CODE_CORE = r'(?<![A-Za-z0-9_])[Cc][Oo][Dd][Ee](\d+)(?!\d)'
_Q_OPEN = '"\'{(<[«' + chr(0x201C) + chr(0x2018)
_Q_CLOSE = '"\'})>]»' + chr(0x201D) + chr(0x2019)
_PLACEHOLDER_LOOSE_RE = re.compile(
    '[' + re.escape(_Q_OPEN) + r']\s*' + _CODE_CORE
    + r'\s*[' + re.escape(_Q_CLOSE) + ']'
    + '|' + _CODE_CORE)   # wrapped form first; else the bare word
# Any marker-like token left in a finished translation
_PLACEHOLDER_LEAK_RE = re.compile(r'(?<![A-Za-z0-9_])[Cc][Oo][Dd][Ee]\d+(?!\d)')


def _leaked_placeholder(result: str, original: str) -> bool:
    """True if the translation still holds a «CODEn» marker or a rewrite
    of one ("CODE1", code1, ...) that the source text itself doesn't have."""
    if _PLACEHOLDER_RE.search(result):
        return True
    in_source = {t.upper() for t in _PLACEHOLDER_LEAK_RE.findall(original or "")}
    return any(t.upper() not in in_source
               for t in _PLACEHOLDER_LEAK_RE.findall(result))


def _polish_rejection(original: str, polished: str) -> str | None:
    """Reason to reject a polished line, or None: the same placeholder and
    name-code guards a translation has to pass (both texts are raw game
    text with codes restored)."""
    if _leaked_placeholder(polished, original):
        return "polish left an unknown «CODE» placeholder"
    name_code = output_checks.name_code_mismatch(original, polished)
    if name_code:
        return f"polish lost a name code: {name_code}"
    return None


def _is_reasoning_model(model: str) -> bool:
    """OpenAI reasoning models (gpt-5*, o1/o3/o4...) reject temperature and
    use max_completion_tokens instead of max_tokens."""
    m = (model or "").lower()
    return m.startswith("gpt-5") or bool(re.match(r'o\d', m))


def _accepts_sampling_params(provider: str, model: str) -> bool:
    """True if this provider/model is known to accept temperature, max_tokens
    and frequency_penalty.

    An allow-list: models not known to accept them get max_completion_tokens
    and no temperature. Newer OpenAI models (gpt-5*, gpt-6*, o*) and Claude
    4.7+ return a 400 error for temperature.
    """
    if provider in ("Ollama (Local)", "DeepSeek", "Google Gemini"):
        return True
    if provider == "OpenAI":
        return (model or "").lower().startswith(("gpt-4", "gpt-3.5"))
    if provider == "Custom":
        # Unknown server: keep the old name-based rule.
        return not _is_reasoning_model(model)
    if provider == "OpenRouter":
        # Same name-based rule as Custom, on the part after the vendor
        # ("openai/gpt-5.6-sol" -> "gpt-5.6-sol"). OpenRouter also drops
        # parameters a model does not support instead of failing.
        return not _is_reasoning_model((model or "").rsplit("/", 1)[-1])
    return False  # Anthropic, and any provider not listed above


def _estimate_num_ctx(messages: list, num_predict: int, floor: int = 4096) -> int:
    """Context window sized to the prompt: ~2 chars/token (JP-heavy), capped 16K."""
    chars = sum(len(m.get("content", "")) for m in messages
                if isinstance(m.get("content", ""), str))
    return min(NUM_CTX_CAP, max(floor, chars // 2 + num_predict))


def _ipv4_loopback(url: str) -> str:
    """``url`` with a ``localhost`` host replaced by ``127.0.0.1``.

    On Windows "localhost" is tried as IPv6 ::1 first; Ollama only listens
    on IPv4, so every request waited ~2 s for the refused ::1 attempt before
    falling back (measured: 2.05 s vs 0.001 s per connection, about a third
    of a 10-line batch). Other hosts, the port and the path are unchanged.

    Left as typed when the rewrite could change behaviour: https (a
    certificate issued for "localhost" would no longer match) and any proxy
    setting that would catch 127.0.0.1 (proxy bypass lists such as
    NO_PROXY=localhost or Windows' "<local>" match the name, not the IP).
    """
    from urllib.parse import urlsplit, urlunsplit
    try:
        parts = urlsplit(url)
        if parts.scheme.lower() != "http":
            return url
        if (parts.hostname or "").lower() != "localhost":
            return url
        netloc = "127.0.0.1" + (f":{parts.port}" if parts.port else "")
    except ValueError:  # malformed URL: leave it for requests to report
        return url
    if parts.username or parts.password:
        return url  # credentials in the URL: not ours to rewrite
    new = urlunsplit(parts._replace(netloc=netloc))
    if _proxy_applies(new):
        return url  # keep the old (slower) behaviour rather than route via a proxy
    return new


def _proxy_applies(url: str) -> bool:
    """True when requests would send ``url`` through a proxy (environment
    variables or the Windows proxy settings, with their bypass lists)."""
    try:
        return bool(requests.utils.get_environ_proxies(url))
    except Exception:  # noqa: BLE001  # unreadable proxy config: report "proxied" so the URL is left as typed (safe side)
        return True


# Ollama restarts the model runner whenever num_ctx changes, so the sizes
# sent are rounded up to a few fixed steps (see AIClient._stable_num_ctx).
NUM_CTX_CAP = 16384
_NUM_CTX_STEP = 4096
# The per-model size that sticks for the session never goes above this:
# a bigger request gets its own size once, so a single huge batch doesn't
# pin 12-16K (several GB more VRAM) for the rest of the run.
NUM_CTX_FLOOR_CAP = 8192


def _ctx_bucket(n: int) -> int:
    """Round a context size up to a multiple of 4096, between 4096 and the cap."""
    steps = max(1, -(-int(n) // _NUM_CTX_STEP))  # ceiling division
    return min(NUM_CTX_CAP, steps * _NUM_CTX_STEP)


def _to_pig_latin(text: str) -> str:
    """Convert English text to Pig Latin, preserving «CODEn» placeholders.

    Rules:
    - Vowel-start words: word + "way"  (apple → appleway)
    - Consonant-start words: move leading consonant cluster + "ay"  (string → ingstray)
    - Preserve capitalization pattern
    - Skip control code placeholders, numbers, punctuation-only tokens
    """
    _VOWELS = set("aeiouAEIOU")

    def _pig_word(word: str) -> str:
        if not word:
            return word
        # Skip «CODEn» placeholders
        if "\u00ab" in word or "\u00bb" in word:
            return word
        # Extract leading/trailing non-alpha characters (punctuation, quotes, etc.)
        i = 0
        while i < len(word) and not word[i].isalpha():
            i += 1
        j = len(word) - 1
        while j >= i and not word[j].isalpha():
            j -= 1
        if i > j:
            return word  # No alphabetic core (numbers, punctuation, etc.)
        prefix = word[:i]
        suffix = word[j + 1:]
        core = word[i:j + 1]
        # Detect capitalization
        all_upper = core.isupper() and len(core) > 1
        cap_first = core[0].isupper()
        low = core.lower()
        # Apply Pig Latin rule
        if low[0] in _VOWELS:
            result = low + "way"
        else:
            k = 0
            while k < len(low) and low[k] not in _VOWELS:
                k += 1
            result = low[k:] + low[:k] + "ay"
        # Restore capitalization
        if all_upper:
            result = result.upper()
        elif cap_first:
            result = result[0].upper() + result[1:]
        return prefix + result + suffix

    # Process line by line (preserving \n), then word by word
    lines = text.split("\n")
    return "\n".join(
        " ".join(_pig_word(w) for w in line.split(" "))
        for line in lines
    )




_POLISH_SYSTEM_PROMPT = """\
You are an English editor for a translated Japanese RPG / visual novel, including \
adult (18+) content. The text was already machine-translated from Japanese — your \
job is to make it read like natural English written by someone fluent in anime / \
visual novel localization conventions.

Your job:
- Fix grammar, spelling, awkward phrasing, run-on sentences, missing articles.
- Replace bland or overly literal word choices with idiomatic anime/VN equivalents \
  when the tone calls for it. Examples:
    - Generic anatomy terms → the term that fits the register (clinical, casual, \
      crude, intimate)
    - Stiff "I had a feeling that..." → natural "Felt like..."
    - Translator-ese "It cannot be helped" → natural "Nothing I can do about it"
- Preserve the tone exactly: casual stays casual, dom/sub stays dom/sub, comedic \
  stays comedic. Do not soften or sanitize sexual or violent content.
- Keep character voice consistent within a scene — use the translation history \
  provided to match how each speaker has been talking.
- Do NOT add, remove, or change information. Only improve how it reads.
- Never change who does what to whom or whose body part it is, and keep a \
  first-person narrator as "I".
- Keep capitals on names, speaker labels and item/skill/enemy names.
- Do NOT change character names, honorifics (-san, -chan, -sama, -senpai, -kun, \
  -sensei, -dono), or established glossary terms.
- Code markers like «CODE1», \\N[1], \\C[27], \\F1[...], etc. — output exactly as-is.
- Keep line breaks (\\n) in the same positions.
- Short menu labels, single words, and already-correct lines: output unchanged.
- Output ONLY the polished text. No explanations, no notes, no quotation marks \
  around the output."""


_NAME_SYSTEM_PROMPT = (
    "You are a Japanese to English translator. Translate the given Japanese text "
    "into natural English. Output ONLY the translation, nothing else. "
    "For Japanese names, transliterate them into romaji. "
    "If the text is already in English, output it as-is."
)

# Supported target languages with quality ratings.
# Qwen3.5 9B is the recommended default; Sugoi Ultra 14B is an alternative
# JP→EN specialist (fine-tuned on VN/RPG JP→EN data).
# For other languages: Qwen3 supports 119 languages, trained on 36T tokens.
# Ratings reflect JP→target translation quality specifically.
# 5★/4★ = works well even on 8b models
# 3★    = better with 14b+
# 2★    = 14b+ strongly recommended, may struggle on 8b
# (name, stars, tooltip description)
TARGET_LANGUAGES = [
    ("English",               "\u2605\u2605\u2605\u2605\u2605", "Best — Qwen3.5 9B recommended; Sugoi Ultra 14B is an alternative JP→EN specialist"),
    ("Japanese",              "\u2605\u2605\u2605\u2605\u2605", "Excellent — Qwen's strongest CJK language. For EN→JP, CN→JP, KR→JP translation"),
    ("Chinese (Simplified)",  "\u2605\u2605\u2605\u2605\u2605", "Excellent — Qwen's native language, huge JP\u2194CN corpus. Works well on 8b+"),
    ("Chinese (Traditional)", "\u2605\u2605\u2605\u2605\u2606", "Excellent — close to Simplified, strong CJK support. Works well on 8b+"),
    ("Korean",                "\u2605\u2605\u2605\u2605\u2606", "Excellent — strong CJK family, large JP\u2194KR corpus. Works well on 8b+"),
    ("Spanish",               "\u2605\u2605\u2605\u2605\u2606", "Very good — major language, strong Qwen3 training. Works well on 8b+"),
    ("Portuguese",            "\u2605\u2605\u2605\u2605\u2606", "Very good — large speaker base, solid Qwen3 support. Works well on 8b+"),
    ("French",                "\u2605\u2605\u2605\u2605\u2606", "Very good — major language, strong Qwen3 training. Works well on 8b+"),
    ("German",                "\u2605\u2605\u2605\u2605\u2606", "Very good — major language, strong Qwen3 training. Works well on 8b+"),
    ("Russian",               "\u2605\u2605\u2605\u2606\u2606", "Good — improved in Qwen3, decent JP\u2192RU community. Better with 14b+"),
    ("Italian",               "\u2605\u2605\u2605\u2606\u2606", "Good — well-supported European language in Qwen3. Better with 14b+"),
    ("Polish",                "\u2605\u2605\u2605\u2606\u2606", "Good — improved EU language support in Qwen3. Better with 14b+"),
    ("Dutch",                 "\u2605\u2605\u2605\u2606\u2606", "Good — improved EU language support in Qwen3. Better with 14b+"),
    ("Turkish",               "\u2605\u2605\u2605\u2606\u2606", "Good — well-represented in Qwen3 training. Better with 14b+"),
    ("Indonesian",            "\u2605\u2605\u2605\u2606\u2606", "Good — strong Austronesian support (Alibaba SEA focus). Better with 14b+"),
    ("Vietnamese",            "\u2605\u2605\u2605\u2606\u2606", "Good — improved in Qwen3, growing JP game community. Better with 14b+"),
    ("Thai",                  "\u2605\u2605\u2605\u2606\u2606", "Good — improved in Qwen3, active JP fan-translation scene. Better with 14b+"),
    ("Malay",                 "\u2605\u2605\u2605\u2606\u2606", "Good — strong Austronesian support in Qwen3. Better with 14b+"),
    ("Arabic",                "\u2605\u2605\u2606\u2606\u2606", "Fair — less JP\u2192AR parallel data, RTL script. 14b+ strongly recommended"),
    ("Hindi",                 "\u2605\u2605\u2606\u2606\u2606", "Fair — limited JP\u2192HI parallel data. 14b+ strongly recommended"),
    ("Ukrainian",             "\u2605\u2605\u2606\u2606\u2606", "Fair — Cyrillic training, limited JP parallel data. 14b+ strongly recommended"),
    ("Czech",                 "\u2605\u2605\u2606\u2606\u2606", "Fair — supported EU language, limited JP data. 14b+ strongly recommended"),
    ("Romanian",              "\u2605\u2605\u2606\u2606\u2606", "Fair — supported EU language, limited JP data. 14b+ strongly recommended"),
    ("Hungarian",             "\u2605\u2605\u2606\u2606\u2606", "Fair — supported EU language, limited JP data. 14b+ strongly recommended"),
    ("Tagalog",               "\u2605\u2605\u2606\u2606\u2606", "Fair — Austronesian support, limited JP data. 14b+ strongly recommended"),
    ("Pig Latin",             "\u2605\u2605\u2605\u2605\u2605", "Erfectpay — anslatesTray JP\u2192English enThay igPay atinLay. Qapla'!"),
]

# ── Cloud API provider configuration ────────────────────────────────

PROVIDERS = ["Ollama (Local)", "OpenAI", "Google Gemini", "DeepSeek", "Anthropic", "OpenRouter", "Custom"]

PROVIDER_URLS = {
    "Ollama (Local)": None,            # uses self.base_url
    "OpenAI": None,                    # SDK default
    "Google Gemini": "https://generativelanguage.googleapis.com/v1beta/openai/",
    "DeepSeek": "https://api.deepseek.com/v1",
    "Anthropic": "https://api.anthropic.com/v1",
    "OpenRouter": "https://openrouter.ai/api/v1",
    "Custom": None,                    # uses self.base_url
}

# Built-in suggestions, cheapest first. With an API key the settings dialog
# reads the provider's own list instead (fetch_cloud_models); these are the
# fallback when that call fails. Checked against each provider's deprecation
# page on 2026-11-05: none has a shutdown date.
PROVIDER_MODELS = {
    "Ollama (Local)": [],              # fetched dynamically from Ollama
    "OpenAI": ["gpt-6-luna", "gpt-5.6-luna", "gpt-6-sol"],
    "Google Gemini": [
        "gemini-3.5-flash-lite", "gemini-3.8-flash",
    ],
    "DeepSeek": ["deepseek-flash", "deepseek-v4-pro"],
    "Anthropic": ["claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5"],
    # Verified live 2026-11-06. The :free models have daily limits.
    "OpenRouter": [
        "deepseek/deepseek-chat",
        "nvidia/nemotron-3-ultra-550b-a55b:free",
        "cohere/north-mini-code:free",
    ],
    "Custom": [],
}

# ── Model pricing & config (ported from DazedMTL's getPricingConfig) ──
# Each entry: input/output = $ per 1M tokens, batch_size = lines per API
# request, frequency_penalty = repetition penalty (0 for Gemini).
# Prices are standard (non-batch) rates from each provider's pricing page,
# 2026-11-05. Models without a verified price are left out: the cost line
# then says "unknown" instead of guessing.

MODEL_PRICING = {
    # OpenAI (frequency_penalty only goes to gpt-4*/gpt-3.5 models)
    "gpt-6-luna":                {"input": 0.10,  "output": 0.50,  "batch_size": 30, "frequency_penalty": 0.05},
    "gpt-5.6-luna":              {"input": 0.20,  "output": 1.20,  "batch_size": 30, "frequency_penalty": 0.05},
    "gpt-6-sol":                 {"input": 2.00,  "output": 10.00, "batch_size": 30, "frequency_penalty": 0.05},
    # DeepSeek: peak-hour cache-miss rates (off-peak is half)
    "deepseek-flash":            {"input": 0.30,  "output": 1.20,  "batch_size": 30, "frequency_penalty": 0.05},
    "deepseek-v4-pro":           {"input": 1.32,  "output": 3.96,  "batch_size": 30, "frequency_penalty": 0.05},
    # Anthropic (Haiku 5.5: prompts up to 100K tokens)
    "claude-haiku-5-5":          {"input": 0.10,  "output": 0.50,  "batch_size": 30, "frequency_penalty": 0.0},
    "claude-sonnet-5-5":         {"input": 2.00,  "output": 10.00, "batch_size": 30, "frequency_penalty": 0.0},
    "claude-opus-5-5":           {"input": 4.00,  "output": 20.00, "batch_size": 30, "frequency_penalty": 0.0},
    # Google Gemini (no frequency_penalty support)
    "gemini-3.5-flash-lite":     {"input": 0.30,  "output": 2.50,  "batch_size": 30, "frequency_penalty": 0.0},
    # gemini-3.8-flash: $0.75/$3.75 until 2026-12-31; this is the 2027 rate
    "gemini-3.8-flash":          {"input": 1.50,  "output": 7.50,  "batch_size": 30, "frequency_penalty": 0.0},
}

# Default workers for cloud vs local
CLOUD_DEFAULT_WORKERS = 4
LOCAL_DEFAULT_WORKERS = 1


def get_model_pricing(model: str) -> dict:
    """Get pricing + config for a model.

    Returns dict with keys: input, output ($/1M tokens), batch_size, frequency_penalty.
    Falls back to zeros for unknown models.
    """
    _defaults = {"input": 0.0, "output": 0.0, "batch_size": 10, "frequency_penalty": 0.0}
    # Exact match first
    if model in MODEL_PRICING:
        return {**_defaults, **MODEL_PRICING[model]}
    # Substring match (e.g. "gpt-6-luna-2026-10-14" matches "gpt-6-luna")
    for key, pricing in MODEL_PRICING.items():
        if key in model:
            return {**_defaults, **pricing}
    return _defaults


def cloud_default_batch(model: str) -> int:
    """Batch size an online model should start with.

    The model's pricing-table value, or 30 (the DazedMTL default) for a
    model that isn't listed.
    """
    if model and (model in MODEL_PRICING
                  or any(key in model for key in MODEL_PRICING)):
        return get_model_pricing(model)["batch_size"]
    return 30


def _pos_int(value) -> int | None:
    """A saved setting as a positive int, or None if it is missing/odd."""
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def engine_batch_workers(overrides, is_cloud: bool, model: str,
                         default_batch: int) -> tuple[int, int | None]:
    """Pick the saved batch size / workers set that matches the provider.

    ``batch_size``/``workers`` are the local (Ollama) set, kept under the
    old key names so older files and app versions keep working;
    ``cloud_batch_size``/``cloud_workers`` are the online set.  Returns
    ``(batch, workers)``; workers is None for a local set with no saved
    value (leave the engine's worker count alone).
    """
    if not isinstance(overrides, dict):
        overrides = {}
    if is_cloud:
        batch = _pos_int(overrides.get("cloud_batch_size"))
        workers = _pos_int(overrides.get("cloud_workers"))
        return (batch if batch is not None else cloud_default_batch(model),
                workers if workers is not None else CLOUD_DEFAULT_WORKERS)
    batch = _pos_int(overrides.get("batch_size"))
    return (batch if batch is not None else default_batch,
            _pos_int(overrides.get("workers")))


def calculate_cost(input_tokens: int, output_tokens: int, model: str) -> float:
    """Calculate cost in USD from token counts and model name."""
    pricing = get_model_pricing(model)
    return (input_tokens / 1_000_000) * pricing["input"] + \
           (output_tokens / 1_000_000) * pricing["output"]


# Model ids containing any of these are not text chat models
# (embeddings, speech, images, video, moderation, realtime, search agents...).
_NON_CHAT_MODEL_MARKERS = (
    "embed", "tts", "whisper", "transcribe", "audio", "realtime", "live",
    "dall-e", "image", "imagen", "veo", "lyria", "nano-banana", "omni",
    "moderation", "search", "computer-use", "robotics", "antigravity",
    "codex", "babbage", "davinci", "sora", "aqa",
)


def filter_chat_models(ids) -> list[str]:
    """Keep text chat model ids from a provider's model list, in order.

    Strips the ``models/`` prefix the Gemini endpoint uses, and drops
    blanks, duplicates and non-chat models.
    """
    out: list[str] = []
    for raw in ids:
        if not isinstance(raw, str):
            continue
        mid = raw.strip()
        if mid.startswith("models/"):
            mid = mid[len("models/"):]
        low = mid.lower()
        if not mid or mid in out or any(m in low for m in _NON_CHAT_MODEL_MARKERS):
            continue
        out.append(mid)
    return out


def _lists_text_output(model) -> bool:
    """False only if the listing says the model cannot output text.

    OpenRouter's list carries ``architecture.output_modalities`` (image-only
    models have no "text"). Other providers have no such field, and a
    missing or odd one counts as text: this only ever hides sure non-text models.
    """
    arch = getattr(model, "architecture", None)
    mods = arch.get("output_modalities") if isinstance(arch, dict) else None
    if isinstance(mods, list) and mods:
        return "text" in mods
    return True


def fetch_cloud_models(provider: str, api_key: str,
                       base_url: str | None = None,
                       timeout: float = 10) -> tuple[list[str], bool]:
    """Read the provider's model list. Blocking: call it off the UI thread.

    Returns ``(models, live)``. ``live`` is False when the built-in
    PROVIDER_MODELS list is returned instead: no key, the call failed, or
    the provider listed no chat models. Never returns an empty list for a
    provider that has built-in suggestions.
    """
    fallback = list(PROVIDER_MODELS.get(provider, []))
    if not api_key:
        return fallback, False
    try:
        import openai
        client = openai.OpenAI(api_key=api_key,
                               base_url=base_url or PROVIDER_URLS.get(provider),
                               timeout=timeout, max_retries=0)
        ids = [getattr(m, "id", None) for m in client.models.list()
               if _lists_text_output(m)]
    except Exception as e:
        # Any failure (network, bad key, missing SDK, odd reply) only means
        # "no live list": the caller shows the built-in list and says so.
        # Only the error type is logged: some SDK messages echo part of the key.
        log.warning("Could not read %s's model list (%s)", provider,
                    type(e).__name__)
        return fallback, False
    models = filter_chat_models(ids)
    if not models:
        return fallback, False
    # Built-in suggestions (cheapest first) lead, then the rest A-Z
    first = [m for m in fallback if m in models]
    return first + sorted(m for m in models if m not in first), True

def _build_name_prompt(target_language: str = "English") -> str:
    """Build the short name-translation prompt for a given target language."""
    if target_language in ("English", "Pig Latin"):
        return _NAME_SYSTEM_PROMPT
    return _NAME_SYSTEM_PROMPT.replace("English", target_language)


class AIClient:
    """Unified translation client — local Ollama or cloud APIs (OpenAI, Gemini, DeepSeek, Anthropic)."""

    def __init__(self, base_url: str = "http://localhost:11434", model: str = "qwen3.5:9b"):
        self.base_url = base_url.rstrip("/")
        self.model = model
        # Optional separate model used only for polish_batch / polish.
        # When None, polish reuses self.model. Set to e.g. Sugoi for the
        # "fast translate + slow polish" two-pass workflow.
        self.polish_model: str | None = None
        self.provider = "Ollama (Local)"  # Active provider
        self.api_key = ""                 # Cloud API key in use (active provider's)
        self.api_key_provider = None      # Owner of api_key; None = not known
        self.api_keys: dict[str, str] = {}  # Saved key per cloud provider
        # Key from an old single-key settings file whose owner is unknown:
        # kept in the file, never sent anywhere.
        self.unowned_api_key = ""
        self.system_prompt = SYSTEM_PROMPT  # Customizable system prompt
        self.target_language = "English"   # Target translation language
        self.actor_context = ""  # Character reference for pronoun inference
        self.actor_genders = {}  # {actor_id(int): "male"/"female"/"unknown"}
        self.actor_names = {}    # {actor_id(int): "name string"}
        self.actor_names_en = {}  # {actor_id(int): "English name"} — matches translated [Speaker: X]
        # {speaker name: "male"/"female"/"unknown"} for [Speaker: X] that
        # aren't actors (project setting, see translator/speakers.py)
        self.speaker_genders = {}
        # {(original, context): narrator} for narration lines (narration.py);
        # replaced as a whole by the GUI, read with .get by workers.
        self.narration_pov = {}
        self.glossary = {}       # JP term -> EN translation forced mappings
        self.dazed_mode = False  # DazedMTL mode toggle (batch 30, DazedMTL prompt)
        self.project_type = "rpgmaker_mv"  # "rpgmaker_mv" | "rpgmaker_mz" | "tyranoscript" | "srpgstudio"
        self._managed_proc = None  # subprocess.Popen if we started Ollama
        self._managed_parallel = None  # its OLLAMA_NUM_PARALLEL
        # Largest num_ctx sent per model this session (never shrinks, so
        # Ollama keeps the loaded runner instead of reloading per request)
        self._num_ctx_high: dict[str, int] = {}
        self._num_ctx_lock = threading.Lock()
        # Cost tracking (cloud APIs only) — lock protects parallel worker updates
        self._token_lock = threading.Lock()
        self.session_input_tokens = 0
        self.session_output_tokens = 0
        # Set by the engine on cancel — checked inside multi-request loops
        # (Japanese retry, batch per-entry fallback, variants, rate-limit waits)
        self.cancel_event = threading.Event()
        # Cached OpenAI SDK clients keyed by (provider, api_key, base_url)
        self._openai_clients: dict = {}
        self._openai_lock = threading.Lock()

    @property
    def is_cloud(self) -> bool:
        """True if using a cloud API provider (not local Ollama)."""
        return self.provider != "Ollama (Local)"

    def all_api_keys(self) -> dict[str, str]:
        """Every saved key by provider: ``api_keys`` plus the key in use,
        under its owner (an empty key in use removes that owner's entry).
        A key with no known owner is never included."""
        keys = {p: k for p, k in (self.api_keys or {}).items()
                if isinstance(p, str) and isinstance(k, str) and k.strip()
                and p != "Ollama (Local)"}
        owner = self.api_key_provider
        if owner and owner != "Ollama (Local)":
            if (self.api_key or "").strip():
                keys[owner] = self.api_key.strip()
            else:
                keys.pop(owner, None)
        return keys

    @property
    def _is_sugoi(self) -> bool:
        """True if using a Sugoi model (needs special sampling params)."""
        return self._model_is_sugoi(self.model)

    @staticmethod
    def _model_is_sugoi(model: str) -> bool:
        m = (model or "").lower()
        return "sugoi" in m or "ultra" in m

    def _base_options(self, _model: str | None = None, **overrides) -> dict:
        """Build options dict with model-appropriate defaults.

        Sugoi Ultra recommends: temperature 0.1, top_k 40, top_p 0.95,
        min_p 0.05, repeat_penalty 1.1.  All other models use temp 0 + seed 42.
        ``_model`` overrides which model the defaults are chosen for
        (e.g. the polish model).
        """
        if self._model_is_sugoi(_model or self.model):
            opts = {
                "temperature": 0.1,
                "top_k": 40,
                "top_p": 0.95,
                "min_p": 0.05,
                "repeat_penalty": 1.1,
            }
        else:
            opts = {"temperature": 0, "seed": 42}
        opts.update(overrides)
        return opts

    @property
    def session_cost(self) -> float:
        """Total cost of the current session in USD."""
        return calculate_cost(
            self.session_input_tokens, self.session_output_tokens, self.model
        )

    def reset_session_cost(self):
        """Reset token counters (e.g. at start of a new batch)."""
        self.session_input_tokens = 0
        self.session_output_tokens = 0

    def format_session_cost(self) -> str:
        """Human-readable cost summary for the current session."""
        cost = self.session_cost
        if cost <= 0 and not self.is_cloud:
            return ""
        pricing = get_model_pricing(self.model)
        if self.is_cloud and pricing["input"] == 0 and pricing["output"] == 0:
            # No known price (e.g. a model read from the provider's list)
            return (
                f"Tokens: {self.session_input_tokens:,} in / "
                f"{self.session_output_tokens:,} out | "
                "Cost: unknown (no price on file for this model)"
            )
        return (
            f"Tokens: {self.session_input_tokens:,} in / "
            f"{self.session_output_tokens:,} out | "
            f"Cost: ${cost:,.4f}"
        )

    @property
    def request_url(self) -> str:
        """base_url as requests should use it (see _ipv4_loopback); the
        saved setting and messages keep showing base_url as typed."""
        return _ipv4_loopback(self.base_url)

    def _get_openai_base_url(self) -> str | None:
        """Get the base URL for the OpenAI SDK based on provider."""
        url = PROVIDER_URLS.get(self.provider)
        if url:
            return url
        if self.provider == "Custom":
            return self.request_url
        return None  # SDK default (OpenAI)

    def _chat(self, *, messages: list, stream: bool = False,
              timeout: int = 120, model: str | None = None, **kwargs) -> dict:
        """Send a chat request, routing to Ollama or cloud based on provider.

        ``model`` overrides self.model for this request only (used by polish
        so parallel workers never mutate shared client state).

        Raises:
            ServerUnreachable: connection refused/reset or timeout.
            RateLimited: HTTP 429.
            ConnectionError: other HTTP errors (bad model, 5xx, ...).
            ValueError: response body is not valid JSON.
            RequestCancelled: cancel_event was set before sending or while
                waiting (the request is abandoned; its reply is discarded).
        """
        if self.is_cloud:
            timeout = min(timeout, CLOUD_MAX_TIMEOUT_S)
            return self._run_cancellable(lambda: self._chat_openai(
                messages=messages, timeout=timeout, model=model, **kwargs))
        return self._run_cancellable(lambda: self._chat_ollama(
            messages=messages, stream=stream, timeout=timeout, model=model,
            **kwargs))

    def _run_cancellable(self, fn):
        """Run one blocking request so that Stop returns control at once.

        Every chat request passes through here. The request runs in a daemon
        helper thread; this thread waits for its result or for cancel_event,
        whichever comes first. An abandoned request finishes on its own and
        its reply is dropped (never applied to an entry).
        """
        cancel = self.cancel_event
        if cancel.is_set():
            raise RequestCancelled("Stopped before sending the request")
        box: dict = {}
        done = threading.Event()

        def target():
            try:
                box["result"] = fn()
            except BaseException as e:  # noqa: BLE001 — re-raised in the caller below
                box["error"] = e
            finally:
                done.set()

        threading.Thread(target=target, name="llm-request", daemon=True).start()
        while not done.wait(0.2):
            if cancel.is_set():
                log.info("Stop pressed — abandoning the in-flight request")
                raise RequestCancelled("Stopped while waiting for the reply")
        if "error" in box:
            raise box["error"]
        return box["result"]

    def _chat_ollama(self, *, messages: list, stream: bool = False,
                     timeout: int = 120, model: str | None = None,
                     **kwargs) -> dict:
        """Blocking Ollama /api/chat request (see _chat)."""
        kwargs.pop("json_schema", None)  # cloud-only — Ollama rejects/ignores it
        model = model or self.model
        options = kwargs.get("options")
        if isinstance(options, dict) and options.get("num_ctx"):
            kwargs["options"] = {**options, "num_ctx": self._stable_num_ctx(
                model, options["num_ctx"])}
        payload = {
            "model": model,
            "messages": messages,
            "stream": stream,
            "think": False,    # Disable Qwen3 chain-of-thought (huge speed win)
            "keep_alive": -1,  # Keep model loaded in VRAM indefinitely
            **kwargs,
        }
        try:
            r = requests.post(
                f"{self.request_url}/api/chat",
                json=payload,
                timeout=timeout,
            )
        except (requests.ConnectionError, requests.Timeout) as e:
            raise ServerUnreachable(f"Cannot reach Ollama at {self.base_url}: {e}") from e
        except requests.RequestException as e:
            raise ConnectionError(f"Ollama request failed: {e}") from e
        if r.status_code != 200:
            # Friendly error messages for common failures
            body = r.text[:200]
            if r.status_code == 404:
                raise ModelNotFound(
                    f"Model '{model}' not found. "
                    f"Run: ollama pull {model}"
                )
            if r.status_code == 429:
                raise RateLimited(f"Ollama rate limited (429): {body}")
            raise ConnectionError(
                f"Ollama error {r.status_code}: {body}"
            )
        data = r.json()
        if isinstance(data, dict) and data.get("done_reason") == "length":
            # Hit num_predict: the reply is cut off mid-text.
            raise ReplyTruncated(
                "Ollama reply was cut off at the length limit; not saved")
        return data

    def _stable_num_ctx(self, model: str, wanted: int) -> int:
        """num_ctx to send for this model: the request's need rounded up to
        a fixed step, and never below this model's floor for the session
        (a change of num_ctx makes Ollama reload the model). The floor starts
        at NUM_CTX_FLOOR_CAP (8K), which every normal batch fits in, so the
        first 8K batch no longer reloads a model loaded at 4K; a request
        needing more gets its own bigger size without raising the floor."""
        size = _ctx_bucket(wanted)
        with self._num_ctx_lock:
            floor = self._num_ctx_high.get(model, NUM_CTX_FLOOR_CAP)
            if size <= floor:
                return floor
            self._num_ctx_high[model] = max(floor, min(size, NUM_CTX_FLOOR_CAP))
        return size

    def preload_model(self) -> bool:
        """Load the model into VRAM without generating anything.

        Sends a blank request with keep_alive=-1 so the model stays resident.
        Returns True if the model was loaded successfully.
        """
        if self.is_cloud:
            return True  # Cloud APIs don't need preloading
        try:
            r = requests.post(
                f"{self.request_url}/api/chat",
                json={
                    "model": self.model,
                    "messages": [],
                    "keep_alive": -1,
                    # Same size batches will send, or the first batch reloads.
                    "options": {"num_ctx": self._stable_num_ctx(self.model, 0)},
                },
                timeout=120,  # Model load can take a while
            )
            return r.status_code == 200
        except (requests.RequestException, OSError):
            return False

    def model_cpu_percent(self, model: str) -> int | None:
        """How much of a loaded model Ollama runs on the CPU, 0-100.

        None means "can't tell" (cloud, server down, model not loaded, odd
        reply), never "on the CPU".
        """
        if self.is_cloud or not model:
            return None

        def full_name(name) -> str:
            name = str(name or "").lower()
            return name if ":" in name.rsplit("/", 1)[-1] else name + ":latest"

        try:
            r = requests.get(f"{self.request_url}/api/ps", timeout=10)
            data = r.json() if r.status_code == 200 else None
        except (requests.RequestException, OSError, ValueError) as exc:
            log.debug("Could not read where %s is loaded: %s", model, exc)
            return None
        models = data.get("models") if isinstance(data, dict) else None
        for m in models or []:
            if not isinstance(m, dict) or full_name(m.get("name")) != full_name(model):
                continue
            size, vram = m.get("size"), m.get("size_vram")
            if not isinstance(size, int) or not isinstance(vram, int) or size <= 0:
                return None
            return max(0, min(100, round((size - vram) / size * 100)))
        return None

    def unload_models(self) -> int:
        """Unload all models currently loaded in Ollama VRAM.

        Uses GET /api/ps to list running models, then uses `ollama stop`
        CLI command for each (more reliable than keep_alive=0 API).
        Returns the number of models unloaded, or 0 on failure / cloud.
        """
        if self.is_cloud:
            return 0
        try:
            r = requests.get(f"{self.request_url}/api/ps", timeout=10)
            if r.status_code != 200:
                return 0
            models = r.json().get("models", [])
            count = 0
            for m in models:
                name = m.get("name", "")
                if not name:
                    continue
                # Use CLI stop command — more reliable than API keep_alive=0
                try:
                    subprocess.run(
                        ["ollama", "stop", name],
                        capture_output=True, timeout=15,
                        creationflags=_NO_WINDOW,
                    )
                    count += 1
                    log.info("Stopped model: %s", name)
                except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
                    # Fallback to API method
                    try:
                        requests.post(
                            f"{self.request_url}/api/generate",
                            json={"model": name, "keep_alive": 0},
                            timeout=10,
                        )
                        count += 1
                        log.info("Unloaded model via API: %s", name)
                    except (requests.RequestException, OSError):
                        log.debug("Failed to unload model %s via both CLI and API", name)
            return count
        except (requests.RequestException, OSError) as exc:
            log.debug("Failed to unload models: %s", exc)
            return 0

    def _get_openai_client(self, openai_mod):
        """Return a cached OpenAI SDK client for the current provider/key/url.

        Creating a client per request leaks connection pools; one client per
        (provider, key, base_url) is shared across worker threads.
        """
        base_url = self._get_openai_base_url()
        cache_key = (self.provider, self.api_key, base_url)
        with self._openai_lock:
            client = self._openai_clients.get(cache_key)
            if client is None:
                client = openai_mod.OpenAI(
                    api_key=self.api_key,
                    base_url=base_url,
                    max_retries=1,
                )
                self._openai_clients[cache_key] = client
            return client

    def _chat_openai(self, *, messages: list, timeout: int = 120,
                     model: str | None = None, **kwargs) -> dict:
        """Send a chat request via the OpenAI-compatible SDK (cloud providers).

        Returns a dict in Ollama response format for compatibility:
        ``{"message": {"content": "..."}}``
        """
        try:
            import openai
        except ImportError:
            raise ConnectionError(
                "The 'openai' package is required for cloud API providers.\n"
                "Install it with:  pip install openai"
            )

        client = self._get_openai_client(openai).with_options(timeout=timeout)
        model = model or self.model
        if self.provider == "OpenRouter" and model and _openrouter_model_typo(model):
            # OpenRouter quietly drops a suffix it doesn't recognise:
            # "…:free." / ":fre" was served by the PAID model. Stop instead.
            raise ModelNotFound(
                f"Model name '{model}' looks mistyped (check the end of it; "
                "variants such as :free are lower-case). "
                "OpenRouter would pick a different, possibly paid, model. "
                "Fix it in Settings.")

        # Extract Ollama-style options and map to OpenAI params
        options = kwargs.get("options", {})
        sampling = _accepts_sampling_params(self.provider, model)
        params: dict = {
            "model": model,
            "messages": messages,
        }
        if sampling:
            params["temperature"] = options.get("temperature", 0)
            params["max_tokens"] = options.get("num_predict", 1024)
        else:
            # Newer OpenAI models and Claude: no temperature,
            # max_completion_tokens instead of max_tokens
            params["max_completion_tokens"] = options.get("num_predict", 1024)

        # JSON mode: enforce structured output for batch translation
        fmt = kwargs.get("format")
        json_schema = kwargs.get("json_schema")
        if json_schema and self.provider != "Google Gemini":
            # Strict JSON schema (DazedMTL style) — exact property validation
            params["response_format"] = {
                "type": "json_schema",
                "json_schema": json_schema,
            }
        elif fmt == "json" and self.provider != "Anthropic":
            # Generic JSON mode — ensures valid JSON output.
            # Claude's OpenAI layer returns 400 for json_object; the prompt
            # already asks for JSON only.
            params["response_format"] = {"type": "json_object"}

        # Provider-specific adjustments (ported from DazedMTL)
        model_config = get_model_pricing(model)
        freq_penalty = model_config.get("frequency_penalty", 0.0)

        if self.provider == "Google Gemini":
            # Gemini doesn't support seed or frequency_penalty via compat layer.
            # Gemini 3.x thinks by default and the thinking counts against
            # max_tokens: a 256-token name call came back cut off. "low"
            # keeps replies whole (and cheaper) on every 3.x model, and on
            # the -latest aliases, which point at 3.x.
            if (model.startswith("gemini-")
                    and not model.startswith(("gemini-1", "gemini-2"))):
                params["reasoning_effort"] = "low"
        else:
            seed = options.get("seed")
            if seed is not None:
                params["seed"] = seed
            if freq_penalty > 0 and sampling:
                params["frequency_penalty"] = freq_penalty

        try:
            response = client.chat.completions.create(**params)
        except openai.AuthenticationError:
            raise InvalidApiKey(
                f"Invalid API key for {self.provider}. "
                "Check your key in Settings."
            )
        except openai.APIConnectionError as e:
            # Also covers APITimeoutError (subclass)
            raise ServerUnreachable(f"Cannot reach {self.provider} API: {e}") from e
        except openai.RateLimitError as e:
            if _is_insufficient_quota(e):
                # OpenAI: prepaid credit used up. Retrying can't help.
                raise OutOfCredits(
                    f"{self.provider} says there is no credit left on the "
                    "account (quota used up). Add credit in your billing "
                    "settings, or pick another provider.") from e
            if _is_daily_quota(e):
                # Free-tier daily cap: waiting a minute can't help.
                raise DailyQuotaExceeded(
                    f"Daily free limit reached for {self.provider} — try "
                    "again tomorrow or use a paid/other model.") from e
            raise RateLimited(
                f"Rate limit exceeded for {self.provider}. "
                "Wait a moment and try again."
            ) from e
        except openai.APIStatusError as e:
            if e.status_code == 402:
                raise OutOfCredits(
                    f"{self.provider} says there is no credit left on the "
                    "account. Add credit, or pick a free model.") from e
            text = _error_text(e)
            if e.status_code == 400 and _LOW_CREDIT_RE.search(text):
                # Anthropic: credit balance too low.
                raise OutOfCredits(
                    f"{self.provider} says the credit balance is too low. "
                    "Add credit, or pick another provider.") from e
            if e.status_code in (400, 403):
                # A prompt the provider's filter refused (Gemini can answer
                # this way instead of with finish_reason=content_filter).
                reasons = _block_reasons(getattr(e, "body", None))
                if not reasons and _BLOCKED_WORD_RE.search(text):
                    reasons = list(dict.fromkeys(_BLOCK_TOKEN_RE.findall(text)))
                if reasons:
                    raise ContentBlocked(
                        _blocked_message(self.provider, reasons)) from e
            fatal = _model_error_message(e.status_code, text, self.provider, model)
            if fatal:
                raise ModelNotFound(fatal) from e
            raise ConnectionError(f"{self.provider} API error ({e.status_code}): {e.message}")

        served = getattr(response, "model", None)
        if (self.provider == "OpenRouter" and model.endswith(":free")
                and isinstance(served, str) and served
                and not served.endswith(":free")):
            raise FatalProviderError(
                f"OpenRouter answered '{model}' with the paid model "
                f"'{served}'. Stopped so you aren't charged; try again "
                "later or pick another free model.")

        content = ""
        if response.choices:
            choice = response.choices[0]
            message = getattr(choice, "message", None)
            finish = getattr(choice, "finish_reason", None)
            text = getattr(message, "content", None) if message is not None else None
            if message is None or finish == "content_filter":
                # Safety filter: no message, or a filtered (possibly partial)
                # one. Partial text is never saved as a translation.
                raise ContentBlocked(_blocked_message(
                    self.provider, _block_reasons(response)))
            if finish == "length":
                # Cut off at the token limit: the text ends mid-sentence
                # (or mid-JSON for a batch).
                raise ReplyTruncated(
                    f"{self.provider} reply was cut off at the length limit; "
                    "not saved")
            content = text or ""

        # Track token usage for cost calculation (thread-safe for parallel workers)
        if hasattr(response, "usage") and response.usage:
            with self._token_lock:
                self.session_input_tokens += response.usage.prompt_tokens or 0
                self.session_output_tokens += response.usage.completion_tokens or 0

        # Return in Ollama format so all callers stay unchanged
        return {"message": {"content": content}}

    def vision_chat(self, image_base64: str, prompt: str,
                    system: str = "", timeout: int = 180) -> str:
        """Send an image + text prompt to the model (multimodal).

        Works with Qwen 3.5 and other multimodal models via Ollama.
        For cloud APIs, uses the OpenAI vision message format.

        Args:
            image_base64: Base64-encoded image data.
            prompt: Text prompt to send alongside the image.
            system: Optional system prompt.
            timeout: Request timeout in seconds.

        Returns:
            Model response text (thinking blocks stripped).
        """
        messages = []
        if system:
            messages.append({"role": "system", "content": system})

        if self.is_cloud:
            # OpenAI vision format: content is an array of parts
            messages.append({
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {
                        "url": f"data:image/png;base64,{image_base64}",
                    }},
                ],
            })
            resp = self._chat_openai(messages=messages, timeout=timeout)
        else:
            # Ollama multimodal format: images array on the message
            messages.append({
                "role": "user",
                "content": prompt,
                "images": [image_base64],
            })
            payload = {
                "model": self.model,
                "messages": messages,
                "stream": False,
                "think": False,
                "keep_alive": -1,
                "options": {"temperature": 0, "num_predict": 4096},
            }
            r = requests.post(
                f"{self.request_url}/api/chat",
                json=payload,
                timeout=timeout,
            )
            if r.status_code != 200:
                body = r.text[:200]
                if r.status_code == 404:
                    raise ModelNotFound(
                        f"Model '{self.model}' not found. "
                        f"Run: ollama pull {self.model}"
                    )
                raise ConnectionError(
                    f"Ollama vision error {r.status_code}: {body}"
                )
            resp = r.json()

        raw = resp.get("message", {}).get("content", "")
        return self._strip_thinking(raw)

    def is_available(self) -> bool:
        """Check if the translation backend is reachable."""
        if self.is_cloud:
            return self._is_available_cloud()
        try:
            r = requests.get(f"{self.request_url}/api/tags", timeout=5)
            return r.status_code == 200
        except (requests.RequestException, ValueError, OSError):
            return False

    def _is_available_cloud(self) -> bool:
        """Check if a cloud API provider is reachable with the configured key."""
        try:
            import openai
            client = openai.OpenAI(
                api_key=self.api_key,
                base_url=self._get_openai_base_url(),
                timeout=10,
            )
            # Lightweight call — list models to verify key + connectivity
            client.models.list()
            return True
        except Exception:
            return False

    # ── Ollama process management ─────────────────────────────────

    def is_local_server(self) -> bool:
        """True when base_url points at this machine (only then can a
        local start/restart help)."""
        from urllib.parse import urlparse
        try:
            host = (urlparse(self.base_url).hostname or "").lower()
        except ValueError:
            return False
        return host in ("localhost", "127.0.0.1", "::1", "0.0.0.0")

    def owns_server(self) -> bool:
        """True while an Ollama we started ourselves is running."""
        return bool(self._managed_proc and self._managed_proc.poll() is None)

    @staticmethod
    def external_ollama_running() -> bool:
        """True if an ollama.exe is running (Windows; False elsewhere)."""
        if os.name != "nt":
            return False
        try:
            out = subprocess.run(
                ["tasklist", "/FI", "IMAGENAME eq ollama.exe", "/NH"],
                capture_output=True, text=True, timeout=5,
                creationflags=_NO_WINDOW,
            ).stdout
        except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
            return False
        return "ollama.exe" in out.lower()

    def stop_server(self, kill_external: bool = False):
        """Stop the Ollama this app started.

        Only with ``kill_external`` (which callers pass solely after the
        user confirmed it) is the OllamaService stopped and every other
        ollama.exe killed -- that also stops Ollama for any other app.
        """
        # 1. Kill our own managed subprocess (and its model runners)
        self._end_managed_proc("Stopping", wait_s=5)

        if kill_external:
            # 2. Stop the Windows service (if running)
            try:
                subprocess.run(
                    ["net", "stop", "OllamaService"],
                    capture_output=True, timeout=10,
                )
            except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as e:
                # Usually "no such service"; the taskkill below still runs.
                log.debug("net stop OllamaService failed: %s", e)

            # 3. Kill any remaining ollama.exe processes with their runners
            # (/T: without it every runner is orphaned, holding RAM/VRAM).
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/IM", "ollama.exe"],
                    capture_output=True, timeout=10,
                )
            except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as e:
                log.warning("taskkill ollama.exe failed: %s", e)

        # Brief pause to let ports release (and dying runners exit)
        time.sleep(0.5)
        # 4. Runners orphaned by this or an earlier stop (or a crash)
        ollama_procs.kill_orphan_runners()

    def _end_managed_proc(self, verb: str, wait_s: float):
        """End the Ollama we started, with its whole process tree."""
        proc = self._managed_proc
        self._managed_parallel = None
        if not (proc and proc.poll() is None):
            self._managed_proc = None
            return
        log.info("%s managed Ollama subprocess (PID %d)", verb, proc.pid)
        if not ollama_procs.kill_tree(proc.pid):
            # Not Windows, or taskkill failed: end at least the server.
            proc.terminate()
        try:
            proc.wait(timeout=wait_s)
        except subprocess.TimeoutExpired:
            proc.kill()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                log.warning("Managed Ollama (PID %d) did not exit after kill",
                            proc.pid)
        self._managed_proc = None

    def restart_server(self, num_parallel: int = 2,
                       kill_external: bool = False) -> bool:
        """(Re)start Ollama with OLLAMA_NUM_PARALLEL set.

        Stops the Ollama this app started (and, only with
        ``kill_external``, every other one), then starts a new one as a
        managed subprocess. Returns True if the server becomes reachable.
        Without ``kill_external`` an Ollama started by someone else is
        never touched -- if one is still running, nothing is started.
        """
        if (self.owns_server() and self._managed_parallel == num_parallel
                and self.is_available()):
            # Our Ollama already runs with this many slots: a restart would
            # only unload the model (and used to orphan its runner).
            log.info("Ollama already running with OLLAMA_NUM_PARALLEL=%d; "
                     "not restarting", num_parallel)
            return True
        self.stop_server(kill_external=kill_external)
        if not kill_external and self.external_ollama_running():
            log.warning("Another Ollama is running; not killing it without "
                        "the user's permission")
            return self.is_available()

        # Find ollama executable
        ollama_exe = self._find_ollama_exe()
        if not ollama_exe:
            log.error("Could not find ollama.exe")
            return False

        # Build environment with OLLAMA_NUM_PARALLEL
        env = os.environ.copy()
        env["OLLAMA_NUM_PARALLEL"] = str(num_parallel)

        log.info("Starting Ollama: %s serve (OLLAMA_NUM_PARALLEL=%d)", ollama_exe, num_parallel)
        try:
            self._managed_proc = subprocess.Popen(
                [ollama_exe, "serve"],
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=_NO_WINDOW,
            )
        except (FileNotFoundError, OSError) as e:
            log.error("Failed to start Ollama: %s", e)
            return False
        self._managed_parallel = num_parallel

        # Wait for server to become reachable (up to 15s)
        for _ in range(30):
            time.sleep(0.5)
            if self.is_available():
                log.info("Ollama server ready (PID %d)", self._managed_proc.pid)
                return True
            # Check if process died
            if self._managed_proc.poll() is not None:
                log.error("Ollama process exited with code %d", self._managed_proc.returncode)
                self._managed_proc = None
                return False

        log.error("Ollama server did not become reachable within 15s")
        return False

    def cleanup(self):
        """Kill managed Ollama subprocess and its runners. Call on app exit.

        Also ends Ollama runners whose server is already gone (see
        ollama_procs); an Ollama someone else runs is never touched.
        """
        self._end_managed_proc("Cleaning up", wait_s=3)
        ollama_procs.kill_orphan_runners()

    @staticmethod
    def _find_ollama_exe() -> str | None:
        """Locate the ollama executable on the system."""
        # Check PATH first
        name = "ollama.exe" if os.name == "nt" else "ollama"
        for path_dir in os.environ.get("PATH", "").split(os.pathsep):
            candidate = os.path.join(path_dir, name)
            if os.path.isfile(candidate):
                return candidate
        # Common install locations on Windows
        for base in [
            os.path.expandvars(r"%LOCALAPPDATA%\Programs\Ollama"),
            os.path.expandvars(r"%LOCALAPPDATA%\Ollama"),
            r"C:\Program Files\Ollama",
        ]:
            candidate = os.path.join(base, "ollama.exe")
            if os.path.isfile(candidate):
                return candidate
        return None

    def list_models(self) -> list:
        """Get list of available model names."""
        if self.is_cloud:
            return list(PROVIDER_MODELS.get(self.provider, []))
        try:
            r = requests.get(f"{self.request_url}/api/tags", timeout=10)
            r.raise_for_status()
            data = r.json()
            return [m["name"] for m in data.get("models", [])]
        except (requests.RequestException, KeyError, ValueError, OSError):
            return []

    def translate_name(self, text: str, hint: str = "") -> str:
        """Translate a short string (name, title, profile) with glossary
        support.  Returns original on failure.

        Args:
            text: The Japanese text to translate.
            hint: Context hint like "character name", "game title", etc.
        """
        if not text or not text.strip():
            return text
        parts: list[str] = []
        if hint:
            parts.append(f"Context: this is a {hint} from an RPG game.")
        filtered_glossary = self._filter_glossary(text)
        if filtered_glossary:
            glossary_str = "\n".join(
                f"  {jp} → {self._glossary_en_lower(en, jp)}"
                for jp, en in filtered_glossary.items())
            parts.append(f"REQUIRED glossary — use these EXACT translations:\n{glossary_str}")
        parts.append(f"Translate this:\n{text}")
        user_msg = "\n\n".join(parts)
        try:
            data = self._chat(
                messages=[
                    {"role": "system", "content": _build_name_prompt(self.target_language)},
                    {"role": "user", "content": user_msg},
                ],
                timeout=30,
                options=self._base_options(num_predict=256, num_ctx=4096),
            )
            result = self._strip_thinking(data.get("message", {}).get("content", "").strip())
            if result and self.target_language == "Pig Latin":
                result = _to_pig_latin(result)
            return result if result else text
        except (requests.RequestException, ConnectionError, ValueError):
            return text

    def translate_names_batch(self, items: list[tuple[str, str, str]]) -> dict[str, str]:
        """Translate multiple short strings (names, titles) in one API call.

        Args:
            items: List of (key, text, hint) tuples.

        Returns:
            Dict mapping key -> translated text.  Missing/failed keys
            are omitted; caller should fall back to originals.
        """
        if not items:
            return {}

        # Build JSON payload  {key: text}
        payload = {key: text for key, text, _hint in items}

        # Collect glossary from all texts combined
        all_text = "\n".join(text for _key, text, _hint in items)
        filtered_glossary = self._filter_glossary(all_text)

        user_msg = ""
        if filtered_glossary:
            glossary_str = "\n".join(
                f"  {jp} → {self._glossary_en_lower(en, jp)}"
                for jp, en in filtered_glossary.items())
            user_msg += f"REQUIRED glossary — use these EXACT translations:\n{glossary_str}\n\n"

        payload_json = json.dumps(payload, ensure_ascii=False, indent=2)
        user_msg += (
            "Translate the following JSON. Each value is a short name, title, or description from an RPG game.\n"
            "Respond with ONLY a JSON object using the EXACT same keys, "
            "where each value is the translated text:\n\n"
            f"{payload_json}"
        )

        name_sys = (
            _build_name_prompt(self.target_language) + "\n\n"
            "CRITICAL: You must respond with a valid JSON object. "
            "Use the exact same keys from the input. "
            "Do not add any text outside the JSON."
        )

        num_predict = min(256 * len(items), 4096)

        try:
            data = self._chat(
                messages=[
                    {"role": "system", "content": name_sys},
                    {"role": "user", "content": user_msg},
                ],
                timeout=60 + 10 * len(items),
                format="json",
                options=self._base_options(
                    num_predict=num_predict,
                    num_ctx=min(8192, max(4096, 512 * len(items))),
                ),
            )
            raw = self._strip_thinking(data.get("message", {}).get("content", "").strip())
            if not raw:
                return {}
        except (requests.RequestException, ConnectionError, ValueError):
            return {}

        expected_keys = [key for key, *_ in items]
        parsed = self._parse_batch_response(raw, expected_keys)

        results = {}
        for key, text, _hint in items:
            translated = parsed.get(key, "")
            if translated and translated != text:
                if self.target_language == "Pig Latin":
                    translated = _to_pig_latin(translated)
                results[key] = translated
        return results

    # ── Placeholder system ──────────────────────────────────────

    @staticmethod
    def _strip_thinking(text: str) -> str:
        """Remove Qwen3 <think>...</think> reasoning blocks from output.

        Also drops an unclosed <think> (truncated output) and everything after it.
        """
        text = _THINK_RE.sub('', text)
        text = _THINK_UNCLOSED_RE.sub('', text)
        return text.strip()

    @staticmethod
    def _strip_notes(text: str, original: str = "") -> str:
        """Remove translator notes/commentary the LLM sometimes appends.

        If ``original`` (the source text) itself contains a separator line
        (e.g. a "——" dramatic pause), separator lines in the output are real
        content and only labelled notes (TL note:, Translator's note: ...)
        are stripped.
        """
        if original and _SOURCE_SEP_LINE_RE.search(original):
            out = _NOTE_STRIP_NO_SEP_RE.sub('', text).rstrip()
        else:
            out = _NOTE_STRIP_RE.sub('', text).rstrip()
            # Unlabelled text after a bare separator is only treated as a
            # note when everything before the separator already accounts
            # for every source line -- otherwise it is the rest of the
            # translation (a scene break the source drew differently).
            m = _BARE_SEP_LINE_RE.search(out)
            if m:
                before = out[:m.start()]
                src_lines = len(original.split("\n")) if original else 1
                if before.count("\n") + 1 >= src_lines:
                    out = before.rstrip()
        if out != text.rstrip():
            log.info("Stripped translator note/commentary: %r",
                     text[len(out):].strip()[:200])
        return out

    @staticmethod
    def _contains_japanese(text: str) -> bool:
        """Check if text still contains Japanese characters (hiragana/katakana/kanji).

        Used to detect incomplete translations where the LLM left Japanese
        in the output. Ignores text inside «CODEn» placeholders.
        """
        # Remove code placeholders before checking
        cleaned = re.sub(r'\u00abCODE\d+\u00bb', '', text)
        return bool(JAPANESE_RE.search(cleaned))

    # Extract regex: same as CONTROL_CODE_RE but captures an optional
    # trailing space so it survives the LLM round-trip.  Without this,
    # "\C[0] Karen" → «CODE1» Karen → LLM drops space → «CODE1»Karen
    # → restore → "\C[0]Karen" (missing space).  By storing "\C[0] "
    # (with space), restore always puts it back.
    _EXTRACT_RE = re.compile(
        r'(?:' + CONTROL_CODE_RE.pattern + r')( ?)'
    )
    _EXTRACT_RE_TYRANO = re.compile(
        r'(?:' + TYRANO_CODE_RE.pattern + r')( ?)',
        re.IGNORECASE,
    )
    # Ren'Py: text tags AND [variable] interpolations are protected -- a
    # translated "[player]" would break the substitution in-game.
    _EXTRACT_RE_RENPY = re.compile(
        r'(?:' + RENPY_TAG_RE.pattern + r'|' + RENPY_INTERP_RE.pattern
        + r')( ?)',
    )

    def _extract_codes(self, text: str) -> tuple:
        """Replace control codes with opaque placeholders.

        Uses «CODE1», «CODE2», etc. — a format the LLM will treat as
        untouchable markup rather than a fillable template variable.
        Captures a trailing space (if present) as part of the stored
        value so it's always restored even if the LLM drops it.

        Automatically uses the TyranoScript tag regex when project_type
        is "tyranoscript".

        Returns:
            (cleaned_text, mapping) where mapping is {"«CODE1»": "\\C[2]", ...}
        """
        if self.project_type == "tyranoscript":
            regex = self._EXTRACT_RE_TYRANO
        elif self.project_type == "renpy":
            regex = self._EXTRACT_RE_RENPY
        else:
            regex = self._EXTRACT_RE
        mapping = {}
        counter = [0]

        def _replace(m):
            counter[0] += 1
            key = f"\u00abCODE{counter[0]}\u00bb"  # «CODE1», «CODE2», ...
            mapping[key] = m.group(0)  # includes trailing space if present
            return key

        cleaned = regex.sub(_replace, text)
        return cleaned, mapping

    @staticmethod
    def _restore_codes(text: str, mapping: dict) -> str:
        """Put control codes back from placeholders.

        First normalizes LLM-mangled forms (<<CODE1>>, [CODE1], « CODE 1 »)
        back to «CODE1» so they restore instead of leaking into the game.
        """
        text = _PLACEHOLDER_NORMALIZE_RE.sub('«CODE\\1»', text)
        # Looser rewrites ("CODE1", code1, {CODE1}) are put back only when
        # it's unambiguous: the number is one of this line's codes, it
        # appears once, and neither the marker nor the code itself is
        # already in the reply. Anything else stays and the leak guard
        # rejects the line.
        loose = [m.group(1) or m.group(2)
                 for m in _PLACEHOLDER_LOOSE_RE.finditer(text)]
        if loose:
            def _fix(m):
                n = m.group(1) or m.group(2)
                key = f"«CODE{n}»"
                code = mapping.get(key)
                if (code is None or loose.count(n) != 1 or key in text
                        or (code.strip() and code.strip() in text)):
                    return m.group(0)
                return key
            text = _PLACEHOLDER_LOOSE_RE.sub(_fix, text)
        for key, code in mapping.items():
            text = text.replace(key, code)
        return text

    def _convert_jp_brackets(self, text: str) -> str:
        """Convert Japanese brackets to English equivalents.

        For TyranoScript projects, speech quotes 「」『』 are stripped
        instead of converted to "", since dialogue is already in speech
        boxes and quotes are visual noise.
        """
        strip_quotes = self.project_type in _VN_ENGINES
        for jp, en in _JP_BRACKETS.items():
            if strip_quotes and en == '"':
                text = text.replace(jp, '')
            else:
                text = text.replace(jp, en)
        return text

    # Regex to detect \N[n] actor name codes among extracted codes
    _ACTOR_NAME_CODE_RE = re.compile(r'\\[Nn]\[(\d+)\]')

    def _build_code_hints(self, code_map: dict) -> str:
        """Build hints mapping «CODEn» placeholders to actor names and genders.

        When \\N[1] gets replaced by «CODE3», the LLM has no idea that
        «CODE3» refers to a specific character. This method detects \\N[n]
        codes in the mapping and creates an explicit hint so the LLM can
        use correct pronouns for referenced characters.
        """
        hints = self._code_hint_lines(code_map)
        if not hints:
            return ""
        return self._CODE_HINT_HEADER + "\n".join(hints)

    _CODE_HINT_HEADER = (
        "Name codes (the game shows a character's name there; copy the marker "
        "itself, never write the name — use the CORRECT pronouns for each):\n"
    )

    def _actor_display_name(self, actor_id: int) -> str:
        """English actor name when known (matches what the LLM outputs), else JP."""
        return (self.actor_names_en.get(actor_id)
                or self.actor_names.get(actor_id)
                or f"Actor {actor_id}")

    def _code_hint_lines(self, code_map: dict, label: str = "") -> list[str]:
        """Hint lines for \\N[n] placeholders in one code map.

        ``label`` (e.g. a batch key "Line3") prefixes each line so per-line
        «CODEn» numbering in a batch doesn't collide.
        """
        if not code_map or not self.actor_genders:
            return []
        hints = []
        prefix = f"{label} " if label else ""
        for placeholder, code in code_map.items():
            m = self._ACTOR_NAME_CODE_RE.match(code)
            if not m:
                continue
            actor_id = int(m.group(1))
            gender = self.actor_genders.get(actor_id, "")
            if not gender or gender == "unknown":
                continue
            name = self._actor_display_name(actor_id)
            if gender == "female":
                pronoun = "she/her"
            elif gender == "male":
                pronoun = "he/him"
            else:
                pronoun = "they/them"
            hints.append(f"  {prefix}{placeholder} = name code for {name} ({pronoun})")
        return hints

    def _build_speaker_hint(self, context: str) -> str:
        """If context identifies a speaker, add their gender as a translation hint.

        The parser embeds ``[Speaker: name]`` in dialogue context from code 101
        headers.  Cross-referencing with actor data lets us tell the LLM
        the speaker's gender so first-person voice and pronoun references
        are accurate.

        Speakers that aren't actors (most VN-style games name speakers only
        in the message header) use the project's ``speaker_genders`` map.
        A costume tag after the name (``守人 私服``) matches the base name.
        """
        speaker = speakers.speaker_of(context)
        if not speaker:
            return ""
        name, gender = self._person_gender(speaker)
        return self._speaker_hint_text(name, gender) if gender else ""

    def _person_gender(self, person: str) -> tuple[str, str]:
        """(display name, "female"/"male"/"") for a speaker or narrator name.

        Actors first (JP or EN name, or the base name of ``守人 私服``), then
        the project's speaker_genders map (through the glossary).
        """
        # Names may already be translated to English (_update_speaker_names),
        # so match against both JP and EN names.
        # Snapshot the dicts — the GUI thread may mutate them mid-batch.
        candidates = [person.lower()]
        base = speakers.base_name(person)
        if base:
            candidates.append(base.lower())
        genders = self.actor_genders.copy()
        names_jp = list(self.actor_names.copy().items())
        names_en = list(self.actor_names_en.copy().items())
        for cand in candidates:
            for actor_id, raw_name in names_jp + names_en:
                if not isinstance(raw_name, str) or raw_name.lower() != cand:
                    continue
                gender = genders.get(actor_id, "")
                if gender in ("female", "male"):
                    return self._actor_display_name(actor_id), gender
        glossary = self.glossary.copy()
        gender = speakers.lookup_speaker_gender(
            person, self.speaker_genders.copy(), glossary)
        return (glossary.get(person) or person), gender

    def _build_narrator_hint(self, original: str, context: str) -> str:
        """Hint for a narration line whose narrator the project knows.

        ``narration_pov`` maps (original, context) of narration lines to the
        narrator whose first-person view they are in (see narration.py).
        """
        pov = self.narration_pov
        narrator = pov.get((original, context or "")) if pov else None
        if not narrator:
            return ""
        name, gender = self._person_gender(narrator)
        who = {"female": f" ({name} is FEMALE)",
               "male": f" ({name} is MALE)"}.get(gender, "")
        return (
            f"Narration: this line is {name}'s own first-person narration{who}. "
            f"Refer to {name} as I/me/my here, never as he/she or by name. "
            "Other characters stay in the third person.\n"
        )

    def _voice_hint(self, original: str, context: str) -> str:
        """Speaker hint for speech, narrator hint for narration."""
        return (self._build_speaker_hint(context or "")
                or self._build_narrator_hint(original, context or ""))

    @staticmethod
    def _speaker_hint_text(name: str, gender: str) -> str:
        if gender == "female":
            return (
                f"Speaker: {name} is FEMALE. "
                "Lines spoken by her use first-person I/me. "
                "Others referring to her use she/her.\n"
            )
        return (
            f"Speaker: {name} is MALE. "
            "Lines spoken by him use first-person I/me. "
            "Others referring to him use he/him.\n"
        )

    def _batch_speaker_hints(self, entries) -> str:
        """Speaker hints for a batch, one per speaker, labelled by line.

        One speaker for every line gives the plain single hint (as before);
        otherwise each hint names its lines ("Line1, Line3: Speaker: ...").
        Lines without a known speaker get no hint.
        """
        by_hint: dict[str, list[str]] = {}
        for key, orig, ctx, _field in entries:
            hint = self._voice_hint(orig, ctx).strip()
            if hint:
                by_hint.setdefault(hint, []).append(key)
        who = self._batch_who_says(entries)
        if not by_hint:
            return who
        if len(by_hint) == 1 and len(next(iter(by_hint.values()))) == len(entries):
            return who + next(iter(by_hint)) + "\n"
        return who + "".join(f"{', '.join(keys)}: {hint}\n"
                             for hint, keys in by_hint.items())

    def _batch_who_says(self, entries) -> str:
        """"Who says each line: Line1 = Yukiko; Line2 = narration; ..."

        Lines in a batch are consecutive, so knowing each line's speaker
        tells the model who "you" is in the next one. Only sent when the
        batch has more than one speaker (or speech and narration mixed).
        """
        labels = []
        for key, orig, ctx, field in entries:
            sp = speakers.speaker_of(ctx or "")
            if sp:
                labels.append((key, self.glossary.get(sp) or sp))
            elif field in ("dialog", "dialogue", "scroll_text"):
                quoted = (orig or "").strip().startswith(
                    (chr(0x300C), chr(0x300E), chr(0xFF08), "(", '"'))
                labels.append((key, "unnamed speaker" if quoted else "narration"))
        if len({who for _, who in labels}) < 2:
            return ""
        return ("Who says each line: "
                + "; ".join(f"{k} = {w}" for k, w in labels) + "\n")

    def _filter_glossary(self, text: str, context: str = "") -> dict[str, str]:
        """Return only glossary entries whose JP term appears in text or context.

        Matches against the raw (untransformed) text so JP bracket forms
        still match.  Simple substring check — fast for typical glossaries.
        """
        if not self.glossary:
            return {}
        search_text = text + "\n" + context
        # Snapshot — the GUI thread may add terms while workers iterate
        return {jp: en for jp, en in self.glossary.copy().items() if jp in search_text}

    @staticmethod
    def _glossary_en_lower(en: str, jp: str = "") -> str:
        """The glossary EN term as it is sent to the model.

        Built-in default-glossary words are title-cased lists ("胸 → Breasts",
        "少女 → Girl"); a single word from there is lowercased so the model
        doesn't capitalise it mid-sentence. Everything else (project and
        user entries: names like "Migaro", items, skills) is sent exactly as
        written, capitals included: lowercasing those made models write
        "migaro". All-caps (HP) and multi-word title case stay as they are.
        """
        if not is_builtin_glossary_pair(jp, en):
            return en
        words = en.split()
        if not words or en.isupper():
            return en
        if len(words) > 1 and all(w[0:1].isupper() for w in words):
            return en
        return en[0].lower() + en[1:]

    def _build_user_message(self, clean_text: str, raw_text: str,
                            code_map: dict, context: str = "",
                            field: str = "",
                            correction: str = "",
                            old_translation: str = "",
                            has_history: bool = False) -> str:
        """Build the user prompt prefix shared by translate/variants.

        Args:
            clean_text: Text with control codes replaced by «CODEn» placeholders.
            raw_text: Original untransformed text (for glossary matching).
            code_map: Placeholder→control-code mapping from _extract_codes().
            context: Surrounding dialogue for coherence.
            field: Entry field type (e.g. "dialog", "name").
            correction: Optional correction hint for retranslation.
            old_translation: The previous bad translation to fix.
            has_history: True if translation history pairs are being sent
                separately as user/assistant messages — when set, we skip
                the redundant "Context (surrounding dialogue)" block to
                save tokens. Speaker hint is still included (gender hint).

        Returns:
            Complete user message string ending with the text to translate.
        """
        parts: list[str] = []
        if self.actor_context:
            parts.append(self.actor_context)
        narrator_hint = self._build_narrator_hint(raw_text, context)
        context = ruby_to_base(context)
        if context:
            # If history pairs are being sent separately, the bulky surrounding-
            # dialogue dump is redundant — but keep the speaker_hint either way
            # because it's a tiny gender disambiguator the history can't replace.
            if not has_history:
                parts.append(
                    f"Context (surrounding dialogue for reference, do NOT translate this):\n{context}"
                )
            speaker_hint = self._build_speaker_hint(context)
            if speaker_hint:
                parts.append(speaker_hint)
                narrator_hint = ""
        if narrator_hint:
            parts.append(narrator_hint)
        if correction and old_translation:
            parts.append(
                f"PREVIOUS TRANSLATION (WRONG — do NOT reuse):\n{old_translation}\n\n"
                f"CORRECTION INSTRUCTIONS: {correction}"
            )
        if code_map:
            parts.append(
                "IMPORTANT: The text contains code markers like «CODE1», «CODE2», etc. "
                "These are internal engine formatting tags — NOT names or variables. "
                "You MUST output them exactly as-is. Do NOT replace them with character "
                "names or any other text."
            )
            code_hints = self._build_code_hints(code_map)
            if code_hints:
                parts.append(code_hints)
        if field:
            if field.startswith("terms."):
                parts.append("Content type: menu/system term")
            else:
                hint = self._FIELD_HINTS.get(field, field)
                parts.append(f"Content type: {hint}")
        # Glossary placed last (right before text) for maximum attention
        filtered_glossary = self._filter_glossary(raw_text, context)
        if filtered_glossary:
            glossary_str = "\n".join(
                f"  {jp} → {self._glossary_en_lower(en, jp)}"
                for jp, en in filtered_glossary.items())
            parts.append(
                f"REQUIRED glossary — use these EXACT translations:\n{glossary_str}"
            )
        parts.append(f"Translate this:\n{clean_text}")
        return "\n\n".join(parts)

    # Fix LLM tokenizer artifacts that split contractions:
    #   "I 've" → "I've"   "Couldn' t" → "Couldn't"   "do n't" → "don't"
    # Handles space before and/or after the apostrophe (ASCII ' or curly ')
    _CONTRACTION_RE = re.compile(
        r"\b(\w+)\s*(['\u2019])\s*(ve|re|ll|t|s|d|m)\b", re.IGNORECASE)

    def _postprocess_result(self, result: str, code_map: dict,
                            source: str = "", field: str = "",
                            original: str = "") -> str:
        """Strip thinking/notes, apply Pig Latin, restore control codes.

        ``source`` is the cleaned source text the LLM saw (placeholders +
        converted brackets); used to avoid stripping content that mirrors it.
        ``field`` is the entry's field type (speaker_name labels are fixed).
        ``original`` is the raw Japanese; a 「...」 line whose reply lost its
        quotes gets them back (not for VN engines, which drop them).
        """
        result = self._strip_thinking(result)
        result = self._strip_notes(result, source)
        # Prompt v2 repairs (line breaks, "……", name/label capitals, leading
        # blank line). Before codes are restored, so a code is never touched.
        result = self._clean_output(source, result, field)
        if self.target_language == "Pig Latin":
            result = _to_pig_latin(result)
        if code_map:
            result = self._restore_codes(result, code_map)
        # Fix contraction spacing artifacts (I 've → I've, Couldn' t → Couldn't)
        result = self._CONTRACTION_RE.sub(r"\1\2\3", result)
        # Strip outer quotes if LLM wrapped the entire translation in them.
        # Only a single wrapping pair (exactly 2 quotes) — `"Yes," she said,
        # "go."` must survive — and only if the source wasn't itself quoted.
        lead = result[:len(result) - len(result.lstrip("\n"))]
        body = result[len(lead):]
        if (body.startswith('"') and body.endswith('"')
                and len(body) > 1 and '\n' not in body
                and body.count('"') == 2
                and not source.lstrip().startswith('"')):
            result = lead + body[1:-1]
        # Strip leading whitespace from continuation lines (JP formatting
        # artifact — continuation 401 lines often have leading spaces that
        # look wrong in English prose).
        if '\n' in result:
            parts = result.split('\n')
            result = parts[0] + '\n' + '\n'.join(
                line.lstrip() for line in parts[1:])
        if (original and self.target_language != "Pig Latin"
                and output_checks.is_message_field(field)
                and self.project_type not in _VN_ENGINES):
            result = output_checks.restore_speech_quotes(original, result)
        return result

    def _clean_output(self, source: str, output: str, field: str = "") -> str:
        """output_checks.clean_output with this client's glossary and actors."""
        return output_checks.clean_output(
            source, output,
            glossary=self.glossary.copy() if self.glossary else None,
            actor_names=self.actor_names.copy(),
            actor_names_en=self.actor_names_en.copy(),
            field=field, target_language=self.target_language)

    # Human-readable labels for RPG Maker entry field types
    _FIELD_HINTS = {
        "dialog": "dialogue line",
        "dialogue": "dialogue line",
        "narration": "narration text",
        "choice": "player choice option",
        "scroll_text": "scrolling narrative text",
        "name": "name",
        "nickname": "character nickname",
        "profile": "character profile/biography",
        "description": "item or skill description",
        "message1": "battle message",
        "message2": "battle message",
        "message3": "battle message",
        "message4": "battle message",
        "gameTitle": "game title",
        "game_title": "game title",
        "displayName": "map location name",
        "note": "developer note",
        "plugin_command": "plugin command text",
        "plugin_param": "plugin configuration text",
        "script_variable": "quest/UI text stored in game variable",
        "speaker_name": "character name shown in dialogue name box",
        "comment": "on-screen comment/notification text",
        "scene_title": "scene/chapter title",
        "jname": "character speaker name definition",
        "ptext": "menu/prompt text",
        "system_ui": "system/UI text",
        "eval_var": "game variable text",
    }

    def translate(self, text: str, context: str = "",
                  correction: str = "", old_translation: str = "",
                  field: str = "",
                  history: list[tuple[str, str]] | None = None) -> str:
        """Translate Japanese text to English using the configured model.

        Args:
            text: The Japanese text to translate.
            context: Optional surrounding dialogue for better coherence.
            correction: Optional user correction hint (e.g. "wrong pronoun").
            old_translation: The previous bad translation to fix.
            field: Entry field type (e.g. "dialog", "name", "choice").

        Returns:
            The English translation string.
        """
        if not text or not text.strip():
            return ""

        # Pre-process: extract control codes → placeholders, convert JP brackets
        clean_text, code_map = self._extract_codes(text)
        clean_text = self._convert_jp_brackets(clean_text)

        user_msg = self._build_user_message(
            clean_text, text, code_map,
            context=context, field=field,
            correction=correction, old_translation=old_translation,
            has_history=bool(history),
        )

        # Build messages: system → history pairs → current request
        messages = [{"role": "system", "content": self.system_prompt}]
        if history:
            for hist_jp, hist_en in self._placeholder_history(history):
                messages.append({"role": "user", "content": f"Translate this:\n{hist_jp}"})
                messages.append({"role": "assistant", "content": hist_en})
        messages.append({"role": "user", "content": user_msg})

        # Size context window to the actual prompt (system prompt + history)
        num_ctx = _estimate_num_ctx(messages, 1024)

        try:
            data = self._chat(
                messages=messages,
                timeout=120,
                options=self._base_options(num_predict=1024, num_ctx=num_ctx),
            )
            result = data.get("message", {}).get("content", "").strip()

            # Guard: treat empty LLM output as a failure so we don't
            # silently mark entries as "translated" with blank text.
            # ValueError (not ConnectionError) — a bad response is not a
            # server-down signal.
            if not self._strip_thinking(result):
                raise ValueError("LLM returned empty translation")

            # Save raw result (with «CODEn» placeholders) before restoring codes
            raw_result = self._strip_thinking(result)
            result = self._postprocess_result(result, code_map, clean_text, field,
                                              original=text)

            # Auto-retry if the translation still contains Japanese characters
            if self._contains_japanese(result) and not self.cancel_event.is_set():
                log.info("Translation contains Japanese — retrying with stronger prompt")
                retry_msg = (
                    "Your translation still contains Japanese characters. "
                    "You MUST translate ALL Japanese text to English. "
                    "Do not leave any hiragana, katakana, or kanji in the output. "
                    "Do not romanize Japanese words — translate them to proper English.\n\n"
                    f"Fix this translation:\n{raw_result}"
                )
                messages_retry = [
                    {"role": "system", "content": self.system_prompt},
                    {"role": "user", "content": user_msg},
                    {"role": "assistant", "content": raw_result},
                    {"role": "user", "content": retry_msg},
                ]
                try:
                    data2 = self._chat(
                        messages=messages_retry,
                        timeout=120,
                        options=self._base_options(num_predict=1024, num_ctx=num_ctx),
                    )
                    retry_result = data2.get("message", {}).get("content", "").strip()
                    if self._strip_thinking(retry_result):
                        result = self._postprocess_result(retry_result, code_map, clean_text, field,
                                                          original=text)
                except FatalProviderError:
                    raise  # bad key / no credit / paid swap: stop the run
                except (requests.RequestException, ConnectionError, ValueError) as exc:
                    # Includes RequestCancelled: keep the first reply, as when
                    # the retry is skipped after Stop.
                    log.debug("Japanese-retry failed, keeping original: %s", exc)

            # A placeholder the model invented or mangled beyond
            # normalisation would be written into the game as "«CODE7»".
            # Same rule as translate_batch(): reject, never ship it.
            # Also catches rewrites like "CODE1" that couldn't be restored.
            if _leaked_placeholder(result, text):
                raise ValueError(
                    "LLM output contains an unknown «CODE» placeholder")
            # A name/variable code the model dropped or replaced with the
            # character's current name ("\n[1]" -> "Shadow"): ask once more,
            # then reject (never write the name into the game)
            reason = output_checks.name_code_mismatch(text, result)
            if reason and not self.cancel_event.is_set():
                log.info("Translation lost a name code (%s) — retrying", reason)
                markers = ", ".join(k for k, v in code_map.items()
                                    if output_checks.name_code_mismatch(v, ""))
                retry_msg = (
                    f"Your translation dropped or replaced these code markers: {markers}. "
                    "Each one is the player's chosen name or a game value. Copy every "
                    "«CODE» marker exactly, the same number of times; never write a name "
                    f"in its place.\n\nFix this translation:\n{raw_result}"
                )
                try:
                    data3 = self._chat(
                        messages=[{"role": "system", "content": self.system_prompt},
                                  {"role": "user", "content": user_msg},
                                  {"role": "assistant", "content": raw_result},
                                  {"role": "user", "content": retry_msg}],
                        timeout=120,
                        options=self._base_options(num_predict=1024, num_ctx=num_ctx),
                    )
                    fixed = data3.get("message", {}).get("content", "").strip()
                    if self._strip_thinking(fixed):
                        result = self._postprocess_result(fixed, code_map, clean_text, field,
                                                          original=text)
                except FatalProviderError:
                    raise
                except (requests.RequestException, ConnectionError, ValueError) as exc:
                    # RequestCancelled included: the check below rejects the line
                    log.debug("Name-code retry failed: %s", exc)
                reason = output_checks.name_code_mismatch(text, result)
            if reason:
                raise ValueError(f"Translation lost a name code: {reason}")
            if _leaked_placeholder(result, text):
                raise ValueError(
                    "LLM output contains an unknown «CODE» placeholder")
            # A single line has no fallback left: note an odd answer, keep it
            for reason in output_checks.problems(clean_text, raw_result):
                log.info("Single translation looks odd: %s", reason)
            return result
        except (ConnectionError, ValueError):
            raise  # keep subclass (ServerUnreachable / RateLimited) intact
        except requests.RequestException as e:
            raise ConnectionError(f"API error: {e}") from e

    def _placeholder_history(self, history: list[tuple[str, str]]) -> list[tuple[str, str]]:
        """Convert history pairs to the same «CODEn» form the current request uses.

        History is stored with raw control codes (\\C[2], \\N[1]); without this
        the model sees raw codes in examples but placeholders in the request.
        """
        out = []
        for hist_jp, hist_en in history:
            # Ruby codes show as their word (history is reference only); other
            # codes become «CODE» markers, never raw "\r[" / "\C[" text
            jp, _ = self._extract_codes(ruby_to_base(hist_jp or ""))
            en, _ = self._extract_codes(ruby_to_base(hist_en or ""))
            out.append((self._convert_jp_brackets(jp), en))
        return out

    def polish(self, text: str) -> str:
        """Polish an existing English translation for grammar and fluency.

        Uses the same placeholder system to protect control codes.
        Returns the polished text, or the original if the model returns
        nothing.  Request failures raise (ConnectionError / ValueError) so
        callers can report them instead of counting a silent no-op as done.
        """
        if not text or not text.strip():
            return text

        clean_text, code_map = self._extract_codes(text)

        user_msg = ""
        if code_map:
            user_msg += (
                "IMPORTANT: The text contains code markers like «CODE1», «CODE2», etc. "
                "These are internal engine formatting tags. "
                "You MUST output them exactly as-is.\n\n"
            )
        user_msg += f"Polish this:\n{clean_text}"

        polish_model = self.polish_model or None
        try:
            data = self._chat(
                messages=[
                    {"role": "system", "content": _POLISH_SYSTEM_PROMPT},
                    {"role": "user", "content": user_msg},
                ],
                timeout=120,
                model=polish_model,
                options=self._base_options(polish_model, num_predict=1024, num_ctx=4096),
            )
        except (ConnectionError, ValueError):
            raise
        except requests.RequestException as e:
            raise ConnectionError(f"API error: {e}") from e
        result = self._strip_thinking(data.get("message", {}).get("content", "").strip())
        if not result:
            return text  # Keep original on empty response

        result = self._clean_output(clean_text, result)
        if code_map:
            result = self._restore_codes(result, code_map)

        # Never write a broken polish into the game: the line is reported
        # and its current translation stays as it was.
        reason = _polish_rejection(text, result)
        if reason:
            raise ValueError(f"Polish rejected: {reason}")
        return result

    # ── Batch JSON translation ──────────────────────────────────

    # Regex for extracting a JSON object from LLM response that may have
    # markdown fences or preamble text around it.
    _JSON_EXTRACT_RE = re.compile(r'\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\}', re.DOTALL)

    @staticmethod
    def _parse_batch_response(raw: str, expected_keys: list[str]) -> dict[str, str]:
        """Parse and validate a batch JSON response from the LLM.

        Handles clean JSON, markdown-fenced JSON, and JSON embedded in text.
        Returns a dict mapping keys to translated strings.
        Raises ValueError if JSON is unparseable or no expected keys found.
        """
        # Try 1: direct parse
        result = None
        try:
            result = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            pass

        # Try 2: strip markdown fences
        if result is None:
            stripped = re.sub(r'```(?:json)?\s*', '', raw).strip()
            stripped = re.sub(r'\s*```\s*$', '', stripped).strip()
            try:
                result = json.loads(stripped)
            except (json.JSONDecodeError, TypeError):
                pass

        # Try 3: regex extract first JSON object
        if result is None:
            m = AIClient._JSON_EXTRACT_RE.search(raw)
            if m:
                try:
                    result = json.loads(m.group(0))
                except (json.JSONDecodeError, TypeError):
                    pass

        if not isinstance(result, dict):
            raise ValueError(f"Could not parse JSON from LLM response: {raw[:200]}")

        # Validate: at least one expected key must be present.
        # A list of strings (model split a multi-line entry) is joined with
        # newlines; any other non-string value (dict, number, mixed list) is
        # rejected so it falls back to single-entry translation instead of
        # writing "['a', 'b']" / "{...}" into the game.
        found = {}
        for k, v in result.items():
            if k not in expected_keys:
                continue
            if isinstance(v, list) and v and all(isinstance(x, str) for x in v):
                v = "\n".join(v)
            if not isinstance(v, str):
                continue
            v = v.strip()
            if v:
                found[k] = v
        if not found:
            raise ValueError(f"No expected keys found in response. Expected {expected_keys}, got {list(result.keys())}")

        return found

    def translate_batch(self, entries: list[tuple[str, str, str, str]],
                        history: list[tuple[str, str]] | None = None) -> dict[str, str]:
        """Translate multiple entries in a single API call using JSON format.

        Mirrors DazedMTL's batch approach: Line1/Line2 keys, JSON schema
        enforcement for cloud APIs, translation history as context, and
        length/content validation with retry.

        Args:
            entries: List of (key, original_text, context, field) tuples.
            history: Recent translation pairs for context continuity.

        Returns:
            Dict mapping key -> translated text (with codes restored).
        """
        if not entries:
            return {}

        # Pre-process each entry: extract codes, convert brackets
        code_maps = {}  # key -> code_map
        payload = {}    # key -> cleaned text
        any_codes = False

        for key, original, _context, _field in entries:
            clean, code_map = self._extract_codes(original)
            clean = self._convert_jp_brackets(clean)
            code_maps[key] = code_map
            payload[key] = clean
            if code_map:
                any_codes = True

        # ── Build messages (DazedMTL-style structure) ──

        # System prompt with batch instruction
        # (JSON rules + a few short examples in this exact format)
        batch_sys = (self.system_prompt + "\n\n"
                     + batch_instructions(self.target_language))

        # Translation history as context (DazedMTL passes previous translations).
        # Folded into the ONE system message: strict chat templates (Qwen 3.5)
        # reject a second system message.
        if history:
            history_lines = []
            for hist_jp, hist_en in self._placeholder_history(history[-10:]):
                history_lines.append(f"JP: {hist_jp}")
                history_lines.append(f"EN: {hist_en}")
            batch_sys += (
                "\n\nTranslation History (for context — maintain consistent "
                "style and pronouns):\n" + "\n".join(history_lines)
            )

        messages = [{"role": "system", "content": batch_sys}]

        # Build user message (context/glossary/actors ONCE for entire batch)
        user_msg = ""
        if self.actor_context:
            user_msg += f"{self.actor_context}\n\n"

        # Use context from the first entry (entries are sequential)
        first_context = ruby_to_base(entries[0][2] or "")
        if first_context:
            # If we sent translation history above, the surrounding-dialogue
            # block is redundant — history already covers prior lines in the
            # event. Skip it to save ~200-500 tokens per request. Always keep
            # the speaker hint (small, gender disambiguator history can't replace).
            if not history:
                user_msg += f"Context (surrounding dialogue for reference, do NOT translate this):\n{first_context}\n\n"
        # Speaker hint per line (a batch can span several speakers)
        user_msg += self._batch_speaker_hints(entries)

        if any_codes:
            user_msg += (
                "IMPORTANT: The text contains code markers like «CODE1», «CODE2», etc. "
                "These are internal engine formatting tags — NOT names or variables. "
                "You MUST output them exactly as-is.\n\n"
            )
            # Code hints per line — each line numbers its «CODEn» from 1, so
            # label hints by key (e.g. "Line3 «CODE1» = ...") to avoid collisions
            hint_lines = []
            for key, cm in code_maps.items():
                hint_lines.extend(self._code_hint_lines(cm, label=key))
            if hint_lines:
                user_msg += self._CODE_HINT_HEADER + "\n".join(hint_lines) + "\n\n"

        # Glossary placed last (before text) for maximum attention from smaller models
        batch_search_text = "\n".join(original for _key, original, _ctx, _field in entries)
        filtered_glossary = self._filter_glossary(batch_search_text, first_context)
        if filtered_glossary:
            glossary_str = "\n".join(
                f"  {jp} → {self._glossary_en_lower(en, jp)}"
                for jp, en in filtered_glossary.items())
            user_msg += f"REQUIRED glossary — use these EXACT translations:\n{glossary_str}\n\n"

        payload_json = json.dumps(payload, ensure_ascii=False, indent=2)
        user_msg += (
            "Translate the following JSON. Each value is a separate line of text to translate.\n"
            "Respond with ONLY a JSON object using the EXACT same keys, "
            "where each value is the translated text:\n\n"
            f"{payload_json}"
        )

        messages.append({"role": "user", "content": user_msg})

        # ── Build JSON schema for cloud APIs (DazedMTL-style strict output) ──
        expected_keys = [key for key, *_ in entries]
        json_schema = None
        if self.is_cloud:
            json_schema = {
                "name": "translation_response",
                "strict": True,
                "schema": {
                    "type": "object",
                    "properties": {k: {"type": "string"} for k in expected_keys},
                    "required": list(expected_keys),
                    "additionalProperties": False,
                },
            }

        # Explicit token budgets for both local and cloud. Ollama's default
        # num_ctx (2-4K) silently truncates the system prompt on big batches;
        # size the window to the prompt (~2 chars/token for JP), cap 16K.
        num_predict = max(2048, min(256 * len(entries), 8192))
        opts = self._base_options(
            num_predict=num_predict,
            num_ctx=_estimate_num_ctx(messages, num_predict),
        )

        try:
            data = self._chat(
                messages=messages,
                timeout=120 + 30 * len(entries),
                format="json",
                json_schema=json_schema,
                options=opts,
            )
        except (ConnectionError, ValueError):
            raise
        except requests.RequestException as e:
            raise ConnectionError(f"API error: {e}") from e
        raw = self._strip_thinking(data.get("message", {}).get("content", "").strip())
        if not raw:
            raise ValueError("Empty response for batch translation")

        parsed = self._parse_batch_response(raw, expected_keys)

        # ── Validate batch response (DazedMTL-style checks) ──
        if len(parsed) < len(entries) * 0.5:
            # Less than half the entries returned — likely a bad response
            raise ValueError(
                f"Batch returned only {len(parsed)}/{len(entries)} entries"
            )

        # Strip notes and restore control codes per-entry
        # Collect entries that still have Japanese for individual retry
        results = {}
        retry_entries = []
        # An answer that belongs to another line (shifted / duplicated, or
        # absurdly long/short for its source) is retried on its own
        shifted = output_checks.batch_problems(payload, parsed)
        for key, translation in parsed.items():
            source = payload.get(key, "")
            translation = self._strip_notes(translation, source)

            # Content validation: empty or suspiciously short translations
            orig = next((o for k, o, _c, _f in entries if k == key), "")
            if key in shifted:
                log.info("Batch entry %s looks misplaced (%s)", key,
                         "; ".join(shifted[key]))
                retry_entries.append((key, orig))
                continue
            if not translation.strip():
                retry_entries.append((key, orig))
                continue
            if len(orig) > 10 and len(translation.strip()) <= 2:
                retry_entries.append((key, orig))
                continue

            if self._contains_japanese(translation):
                if orig:
                    retry_entries.append((key, orig))
                    continue
            # Same cleanup as the single-entry path (Pig Latin, code restore,
            # contraction fix, outer-quote strip, continuation-line lstrip)
            translation = self._postprocess_result(
                translation, code_maps.get(key, {}), source,
                next((f for k, _o, _c, f in entries if k == key), ""),
                original=orig)
            # Placeholder the model invented or mangled beyond normalization —
            # would leak «CODEn» into the game; retry this line on its own.
            if _leaked_placeholder(translation, orig):
                retry_entries.append((key, orig))
                continue
            # A name/variable code dropped or replaced by the name itself
            name_code = output_checks.name_code_mismatch(orig, translation)
            if name_code:
                log.info("Batch entry %s: %s", key, name_code)
                retry_entries.append((key, orig))
                continue
            results[key] = translation

        # Retry entries with Japanese or bad content via single translate().
        # On failure the key is left out so the entry stays untranslated /
        # reported as an error rather than accepting a bad result.
        for key, original in retry_entries:
            if self.cancel_event.is_set():
                break
            log.info("Batch entry %s needs retry (Japanese/empty/short/codes)", key)
            try:
                ctx = next((c for k, _o, c, _f in entries if k == key), "")
                fld = next((f for k, _o, _c, f in entries if k == key), "")
                result = self.translate(text=original, context=ctx, field=fld)
                results[key] = result
            except FatalProviderError:
                raise  # never keep sending after a fatal error
            except RequestCancelled:
                break  # Stop: keep the lines the batch already returned
            except (ConnectionError, ValueError) as exc:
                log.debug("Batch entry %s single retry failed: %s", key, exc)

        return results

    def polish_batch(self, entries: list[tuple[str, str]]) -> dict[str, str]:
        """Polish multiple English translations in a single API call.

        Args:
            entries: List of (key, english_text) tuples.

        Returns:
            Dict mapping key -> polished text (with codes restored).
        """
        if not entries:
            return {}

        code_maps = {}
        payload = {}
        originals = dict(entries)
        any_codes = False

        for key, text in entries:
            clean, code_map = self._extract_codes(text)
            code_maps[key] = code_map
            payload[key] = clean
            if code_map:
                any_codes = True

        user_msg = ""
        if any_codes:
            user_msg += (
                "IMPORTANT: The text contains code markers like «CODE1», «CODE2», etc. "
                "These are internal engine formatting tags. "
                "You MUST output them exactly as-is.\n\n"
            )

        payload_json = json.dumps(payload, ensure_ascii=False, indent=2)
        user_msg += (
            "Polish the following JSON. Each value is a separate English translation to improve.\n"
            "Respond with ONLY a JSON object using the EXACT same keys, "
            "where each value is the polished text:\n\n"
            f"{payload_json}"
        )

        batch_sys = (
            _POLISH_SYSTEM_PROMPT + "\n\n"
            "CRITICAL: You must respond with a valid JSON object. "
            "Use the exact same keys from the input. "
            "Do not add any text outside the JSON."
        )

        expected_keys = [key for key, _ in entries]
        json_schema = None
        if self.is_cloud:
            json_schema = {
                "name": "polish_response",
                "strict": True,
                "schema": {
                    "type": "object",
                    "properties": {k: {"type": "string"} for k in expected_keys},
                    "required": list(expected_keys),
                    "additionalProperties": False,
                },
            }

        messages = [
            {"role": "system", "content": batch_sys},
            {"role": "user", "content": user_msg},
        ]
        polish_model = self.polish_model or None
        num_predict = max(2048, min(256 * len(entries), 8192))
        opts = self._base_options(
            polish_model,
            num_predict=num_predict,
            num_ctx=_estimate_num_ctx(messages, num_predict),
        )

        try:
            data = self._chat(
                messages=messages,
                timeout=120 + 30 * len(entries),
                model=polish_model,
                format="json",
                json_schema=json_schema,
                options=opts,
            )
        except (ConnectionError, ValueError):
            raise
        except requests.RequestException as e:
            raise ConnectionError(f"API error: {e}") from e
        raw = self._strip_thinking(data.get("message", {}).get("content", "").strip())
        if not raw:
            raise ValueError("Empty response for batch polish")

        parsed = self._parse_batch_response(raw, expected_keys)

        results = {}
        for key, translation in parsed.items():
            translation = self._clean_output(payload.get(key, ""), translation)
            if code_maps.get(key):
                translation = self._restore_codes(translation, code_maps[key])
            # A broken polish is left out; the caller retries that line on
            # its own and keeps the current translation if it fails again.
            reason = _polish_rejection(originals.get(key, ""), translation)
            if reason:
                log.info("Batch polish %s rejected: %s", key, reason)
                continue
            results[key] = translation

        return results

    def translate_variants(self, text: str, context: str = "",
                           field: str = "", count: int = 3) -> list:
        """Generate multiple translation variants using different seeds/temperatures.

        Returns:
            List of translation strings.
        """
        variants = []
        # First variant: deterministic (temp=0, seed=42) — the "standard" translation
        try:
            v = self.translate(text=text, context=context, field=field)
            variants.append(v)
        except FatalProviderError:
            raise  # shown by the caller's on_error; more requests can't help
        except (ConnectionError, ValueError):
            pass  # the creative variants below may still succeed

        # Pre-process once for all creative variants
        clean_text, code_map = self._extract_codes(text)
        clean_text = self._convert_jp_brackets(clean_text)
        user_msg = self._build_user_message(clean_text, text, code_map,
                                            context=context, field=field)
        messages = [
            {"role": "system", "content": self.system_prompt},
            {"role": "user", "content": user_msg},
        ]

        # Additional variants: slight temperature for creative variation
        seeds = [123, 456, 789, 1001, 2025]
        for i in range(count - 1):
            if i >= len(seeds) or self.cancel_event.is_set():
                break
            try:
                data = self._chat(
                    messages=messages, timeout=120,
                    options={"temperature": 0.5, "seed": seeds[i],
                             "num_predict": 1024, "num_ctx": 4096},
                )
                result = self._postprocess_result(
                    data.get("message", {}).get("content", "").strip(), code_map,
                    clean_text, field, original=text)
                if result and result not in variants:
                    variants.append(result)
                elif result:
                    # Duplicate — try again with higher temp
                    data2 = self._chat(
                        messages=messages, timeout=120,
                        options={"temperature": 0.8, "seed": seeds[i] + 100,
                                 "num_predict": 1024, "num_ctx": 4096},
                    )
                    result2 = self._postprocess_result(
                        data2.get("message", {}).get("content", "").strip(), code_map,
                        clean_text, field, original=text)
                    if result2 and result2 not in variants:
                        variants.append(result2)
            except FatalProviderError:
                raise
            except (requests.RequestException, ConnectionError, ValueError) as exc:
                log.debug("Variant %d/%d failed: %s", len(variants) + 1, 3, exc)

        return variants
