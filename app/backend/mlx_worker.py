from __future__ import annotations

from latency_trace import trace

import asyncio
import itertools
import logging
import multiprocessing as mp
import os
import queue
import re
import tempfile
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable, Literal

import numpy as np
import soundfile as sf
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger("uvicorn.error")

MODEL_PATH = os.getenv("MODEL_PATH", "mlx-community/gemma-4-e4b-it-8bit")
TEMP_WAV_ROOT = Path(
    os.getenv("LIVETR3_TEMP_WAV_ROOT", os.path.join(tempfile.gettempdir(), "livetr3-mlx"))
)
TEMP_WAV_STALE_SECONDS = max(60, int(os.getenv("TEMP_WAV_STALE_SECONDS", "1800")))
TEMP_WAV_SWEEP_INTERVAL_SECONDS = max(
    30, int(os.getenv("TEMP_WAV_SWEEP_INTERVAL_SECONDS", "300"))
)
PARTIAL_TIMEOUT_SECONDS = max(1.0, float(os.getenv("PARTIAL_TIMEOUT_SECONDS", "8")))
FINAL_TIMEOUT_SECONDS = max(1.0, float(os.getenv("FINAL_TIMEOUT_SECONDS", "45")))
POLISH_TIMEOUT_SECONDS = max(1.0, float(os.getenv("POLISH_TIMEOUT_SECONDS", "10")))
MAINTENANCE_TIMEOUT_SECONDS = max(1.0, float(os.getenv("MAINTENANCE_TIMEOUT_SECONDS", "5")))
AST_MAX_AUDIO_SECONDS = 30
# Tokens per MTP verify step: block - 1 drafted proposals plus the target bonus.
MTP_BLOCK_SIZE = max(2, int(os.getenv("LIVETR3_MTP_BLOCK", "3")))
# Text-only translation has lower MTP acceptance (~45-54% vs ~67% on audio AST),
# so block 2 beats block 3 on both median and p95 (ablation 2026-12-09).
MTP_TRANSLATE_BLOCK_SIZE = max(2, int(os.getenv("LIVETR3_MTP_TRANSLATE_BLOCK", "2")))
# Prefill chunk for cancellable jobs, so a cancel lands between chunks instead
# of after the whole prompt (cancel-to-free p95 0.39 -> 0.07 s, ABBA
# 2026-10-27). 0 keeps one full-speed prefill for every job.
CANCELLABLE_PREFILL_CHUNK = max(0, int(os.getenv("LIVETR3_CANCELLABLE_PREFILL_CHUNK", "32")))
# Reuse the KV of the instruction tokens before the audio across decodes
# (prefill -0.17 s per preview, -0.12 s per final, ABBA 2026-10-28). 0 turns it off.
PREFIX_CACHE = os.getenv("LIVETR3_PREFIX_CACHE", "1") == "1"
MLX_WORKER_START_TIMEOUT_SECONDS = max(
    10.0, float(os.getenv("MLX_WORKER_START_TIMEOUT_SECONDS", "180"))
)
MLX_WORKER_RECOVERY_BACKOFF_SECONDS = max(
    0.0, float(os.getenv("MLX_WORKER_RECOVERY_BACKOFF_SECONDS", "2"))
)

AST_PROMPT = (
    "Transcribe the following speech segment in {src} into {src} text, "
    "then translate it into {tgt}. Transcribe exactly as spoken and preserve "
    "every word, especially negation and quantities. Do not add, omit, or infer words. "
    "When formatting the answer, "
    "first output the transcription in {src}, then one newline, "
    "then output the string '{tgt}: ', then the translation in {tgt}."
)

AST_SOURCE_CONTEXT_CHARS = 240

# Parakeet ASR + accelerated Gemma text-only translation for supported source
# languages (all 25 European languages in parakeet-tdt-0.6b-v3). Uses in-memory
# log-mel (no WAV/ffmpeg), text prefix KV cache, MTP drafting, utterance-scoped
# hint drafting, and exact-source translation reuse.
# Modes: "all" (partials + finals, default), "finals", or "off" (Gemma audio AST).
_FINAL_ASR_COMPAT = os.getenv("LIVETR3_FINAL_ASR", "").strip().lower()
_DEFAULT_PARAKEET_ASR = "off" if _FINAL_ASR_COMPAT == "gemma" else "all"
PARAKEET_ASR = os.getenv("LIVETR3_PARAKEET_ASR", _DEFAULT_PARAKEET_ASR).strip().lower()
PARAKEET_MODEL = os.getenv("LIVETR3_PARAKEET_MODEL", "mlx-community/parakeet-tdt-0.6b-v3")
PARAKEET_LANGUAGES = frozenset({
    "bulgarian", "croatian", "czech", "danish", "dutch", "english", "estonian", "finnish",
    "french", "german", "greek", "hungarian", "italian", "latvian", "lithuanian", "maltese",
    "polish", "portuguese", "romanian", "russian", "slovak", "slovenian", "spanish",
    "swedish", "ukrainian",
})
TRANSLATE_PROMPT = (
    "Translate the following {src} speech transcript into {tgt}. "
    "Output only the {tgt} translation, nothing else.\n\n{text}"
)
TRANSLATE_CACHE_MAX = 32

POLISH_PROMPT = (
    "You will receive a rough transcription. Remove filler words "
    "(um, uh, er, you know, like), fix punctuation, fix capitalization, "
    "and keep the exact meaning and wording. Return ONLY the cleaned text "
    "with no preamble.\n\nTranscription: {text}"
)


@dataclass(slots=True, frozen=True)
class ASTResult:
    original: str
    translation: str
    complete: bool
    truncated: bool


_USE_GEMMA = object()  # Parakeet path declined; fall back to Gemma audio AST


class MTPGenerationError(RuntimeError):
    """One candidate attempt failed; the next attempt uses ordinary decoding."""


class PrefixCacheError(RuntimeError):
    """The cached-prefix attempt failed; the cache is off and the decode reruns uncached."""


class GenerationCancelled(Exception):
    """Raised from the language model's forward call once its job is cancelled."""


def _install_cancel_hook(model: object, check: Callable[[], Callable[[], bool] | None]) -> None:
    """Make every language-model forward call (one per prefill chunk, one per
    decode or MTP verify step) raise GenerationCancelled while check() returns
    a cancel test that is true."""
    language_model = getattr(model, "language_model", None)
    if language_model is None:
        return
    base = type(language_model)

    class CancellableLanguageModel(base):
        def __call__(self, *args, **kwargs):
            cancelled = check()
            if cancelled is not None and cancelled():
                raise GenerationCancelled
            return base.__call__(self, *args, **kwargs)

    CancellableLanguageModel.__name__ = base.__name__
    language_model.__class__ = CancellableLanguageModel


def _mtp_counters(draft: object) -> tuple[int, float, int]:
    return (getattr(draft, "speculative_total_rounds", 0),
            getattr(draft, "speculative_total_accepted", 0.0),
            getattr(draft, "speculative_total_drafted", 0))


class MLXWorker:
    def __init__(self, temp_wav_root: Path | None = None) -> None:
        from mlx_vlm import load

        self._temp_wav_root = temp_wav_root or TEMP_WAV_ROOT / f"gemma-{os.getpid()}"
        self._temp_wav_root.mkdir(parents=True, exist_ok=True)
        sweep_stale_temp_wavs(self._temp_wav_root, TEMP_WAV_STALE_SECONDS)
        self.model, self.processor = load(MODEL_PATH)
        self.config = self.model.config
        self._draft_model = None
        # Utterance-scoped previous decode tokens, drafted (and verified) in the next decode.
        self._hint_draft = None
        self._ast_hint: tuple[int | None, list[int]] = (None, [])
        self._translate_hint: tuple[int | None, list[int]] = (None, [])
        self._translate_cache: dict[tuple[str, str, tuple[str, ...], str], tuple[str, list[int]]] = {}
        self._generation_cancelled: Callable[[], bool] | None = None
        if CANCELLABLE_PREFILL_CHUNK:
            _install_cancel_hook(self.model, lambda: self._generation_cancelled)
        self._prefix_cache = None
        self._text_prefix_cache = None
        if PREFIX_CACHE:
            from prefix_cache import PrefixKVCache, TextPrefixKVCache
            self._prefix_cache = PrefixKVCache(self.model)
            self._text_prefix_cache = TextPrefixKVCache(self.model)
        self._parakeet = None
        if PARAKEET_ASR in {"all", "finals"}:
            try:
                from parakeet_mlx import from_pretrained as load_parakeet
                self._parakeet = load_parakeet(PARAKEET_MODEL)
                trace("parakeet_loaded", model=PARAKEET_MODEL, mode=PARAKEET_ASR)
            except Exception as error:
                logger.exception("Parakeet unavailable; retaining Gemma audio transcription")
                trace("parakeet_unavailable", error=type(error).__name__)
        if os.getenv("LIVETR3_GEMMA_MTP", "1") == "1":
            try:
                from mlx_vlm.speculative.drafters import load_drafter, validate_drafter_compatibility
                draft, kind = load_drafter(
                    os.getenv("LIVETR3_MTP_MODEL", "mlx-community/gemma-4-E4B-it-assistant-bf16"),
                    kind="mtp",
                )
                if kind != "mtp":
                    raise ValueError("LiveTR3 requires an MTP drafter")
                validate_drafter_compatibility(self.model, draft, kind)
                self._draft_model = draft
                trace("mtp_loaded", kind=kind)
                import hint_draft
                self._hint_draft = hint_draft if hint_draft.install() else None
            except Exception as error:
                logger.exception("MTP unavailable; retaining ordinary Gemma decoding")
                trace("mtp_fallback", phase="load", error=type(error).__name__)
        self._warmup()

    def _warmup(self) -> None:
        silent = np.zeros(16_000, dtype=np.float32)
        if self._parakeet is not None:
            try:
                self._transcribe_parakeet(silent)
            except Exception:
                logger.info("Parakeet warmup failed", exc_info=True)
            self._translate_text(
                "Thank you.",
                "English",
                "Spanish",
                custom_vocab=None,
                max_tokens=8,
                priority="partial",
                cancelled=None,
                on_progress=None,
                utterance_id=None,
                record_cache=False,
            )
            self._translate_hint = (None, [])
        self._ast_gemma_audio(
            silent,
            "English",
            "Spanish",
            prior_context=[],
            custom_vocab=None,
            code_switching_enabled=False,
            max_tokens=8,
            priority="partial",
            cancelled=None,
            on_progress=None,
            utterance_id=None,
        )
        self._ast_hint = (None, [])

    def _get_hint(self, attr: str, utterance_id: int | None) -> list[int]:
        stored_uid, stored_tokens = getattr(self, attr, (None, []))
        if utterance_id is None or stored_uid == utterance_id:
            return stored_tokens
        return []

    def _save_hint(
        self,
        attr: str,
        utterance_id: int | None,
        tokens: list[int],
        *,
        completed: bool,
    ) -> None:
        if not tokens:
            return
        stored_uid, stored_tokens = getattr(self, attr, (None, []))
        if completed or stored_uid != utterance_id or len(tokens) > len(stored_tokens):
            setattr(self, attr, (utterance_id, list(tokens)))

    def _should_use_parakeet(
        self,
        src: str,
        priority: Literal["partial", "final"],
        code_switching_enabled: bool,
    ) -> bool:
        if getattr(self, "_parakeet", None) is None or code_switching_enabled:
            return False
        if PARAKEET_ASR == "off":
            return False
        if PARAKEET_ASR == "finals" and priority != "final":
            return False
        return src.strip().lower() in PARAKEET_LANGUAGES

    def _transcribe_parakeet(self, audio_f32_16k: np.ndarray) -> str:
        if audio_f32_16k.size < 160:
            return ""
        import mlx.core as mx
        from parakeet_mlx.audio import get_logmel

        mel = get_logmel(
            mx.array(audio_f32_16k, dtype=mx.float32),
            self._parakeet.preprocessor_config,
        )
        result = self._parakeet.generate(mel)[0]
        return " ".join(result.text.split())

    def _parakeet_and_translate(
        self,
        audio_f32_16k: np.ndarray,
        src: str,
        tgt: str,
        custom_vocab: list[str] | None,
        max_tokens: int,
        priority: Literal["partial", "final"],
        cancelled: Callable[[], bool] | None,
        on_progress: Callable[[str], None] | None,
        utterance_id: int | None,
    ) -> ASTResult | None | object:
        if cancelled is not None and cancelled():
            return None
        started = time.monotonic()
        try:
            source = self._transcribe_parakeet(audio_f32_16k)
        except Exception as error:
            logger.exception("Parakeet transcription failed; falling back to Gemma audio")
            trace("parakeet_failed", priority=priority, error=type(error).__name__)
            return _USE_GEMMA
        asr_seconds = time.monotonic() - started
        if not source:
            trace("parakeet_asr", priority=priority, asr_seconds=asr_seconds,
                  translate_seconds=0.0, words=0, cache_hit=False)
            return ASTResult("", "", False, False)
        if cancelled is not None and cancelled():
            return None
        if src.strip().lower() == tgt.strip().lower():
            if on_progress is not None:
                on_progress(f"{source}\n{tgt.strip()}: {source}")
            trace("parakeet_asr", priority=priority, asr_seconds=asr_seconds,
                  translate_seconds=0.0, words=len(source.split()), cache_hit=True)
            return ASTResult(source, source, True, False)

        translate_started = time.monotonic()
        result, cache_hit = self._translate_text(
            source,
            src,
            tgt,
            custom_vocab=custom_vocab,
            max_tokens=max_tokens,
            priority=priority,
            cancelled=cancelled,
            on_progress=on_progress,
            utterance_id=utterance_id,
        )
        if result is None:
            return None
        if result is _USE_GEMMA:
            return _USE_GEMMA
        trace(
            "parakeet_asr",
            priority=priority,
            asr_seconds=asr_seconds,
            translate_seconds=time.monotonic() - translate_started,
            words=len(source.split()),
            cache_hit=cache_hit,
            truncated=result.truncated,
        )
        return result

    def _translate_text(
        self,
        source: str,
        src: str,
        tgt: str,
        *,
        custom_vocab: list[str] | None,
        max_tokens: int,
        priority: Literal["partial", "final"],
        cancelled: Callable[[], bool] | None,
        on_progress: Callable[[str], None] | None,
        utterance_id: int | None,
        record_cache: bool = True,
    ) -> tuple[ASTResult | None | object, bool]:
        vocabulary = (
            [" ".join(item.split()) for item in custom_vocab if item.strip()][:12]
            if custom_vocab else []
        )
        cache_key = (src.strip().lower(), tgt.strip().lower(), tuple(vocabulary), source)
        cache = getattr(self, "_translate_cache", None)
        if record_cache and cache is not None and cache_key in cache:
            cached_translation, cached_tokens = cache[cache_key]
            self._save_hint("_translate_hint", utterance_id, cached_tokens, completed=True)
            if on_progress is not None and cached_translation:
                on_progress(f"{source}\n{tgt.strip()}: {cached_translation}")
            return ASTResult(source, cached_translation, True, False), True

        from mlx_vlm import stream_generate
        from mlx_vlm.prompt_utils import apply_chat_template

        prompt_prefix = TRANSLATE_PROMPT.format(src=src, tgt=tgt, text="")
        if vocabulary:
            prompt_prefix = (
                f"Names or terms that may appear: {', '.join(vocabulary)}. "
                "Keep them as written.\n\n" + prompt_prefix
            )
        prompt_text = prompt_prefix + source
        formatted = apply_chat_template(
            self.processor,
            self.config,
            prompt_text,
            num_audios=0,
        )
        prefix_idx = formatted.find(prompt_prefix)
        prefix_text = (
            formatted[:prefix_idx + len(prompt_prefix)]
            if prefix_idx != -1 else None
        )
        label = re.compile(
            rf"^\s*(?:\*{{1,2}})?\s*{re.escape(tgt.strip())}\s*(?:\*{{1,2}})?\s*[:：]\s*",
            re.IGNORECASE,
        )

        def clean(text: str) -> str:
            for marker in ("<turn|>", "</s>", "<|end_of_turn|>"):
                text = text.replace(marker, "")
            return label.sub("", text.strip(), count=1).strip(" \n*`_")

        def generate_once(token_budget: int) -> ASTResult | None:
            if cancelled is not None and cancelled():
                return None
            draft = getattr(self, "_draft_model", None)
            draft_kwargs = {}
            counters_before = (0, 0, 0)
            hint = getattr(self, "_hint_draft", None) if draft is not None else None
            hint_before = dict(hint.stats) if hint is not None else {}
            if hint is not None:
                hint.set_hint(self._get_hint("_translate_hint", utterance_id))
            if draft is not None:
                draft_kwargs = dict(
                    draft_model=draft,
                    draft_kind="mtp",
                    draft_block_size=MTP_TRANSLATE_BLOCK_SIZE,
                )
                counters_before = _mtp_counters(draft)
            started = time.monotonic()
            first_response_seconds = None
            prefill_kwargs = {}
            if CANCELLABLE_PREFILL_CHUNK and cancelled is not None:
                prefill_kwargs = dict(prefill_step_size=CANCELLABLE_PREFILL_CHUNK)
            prefix_tokens = None

            def guarded_responses():
                nonlocal prefix_tokens
                cached = None
                text_cache = getattr(self, "_text_prefix_cache", None)
                cache_active = False
                try:
                    if text_cache is not None and prefix_text is not None:
                        cache_active = True
                        cached = text_cache.prepare(self.processor, formatted, prefix_text)
                        cache_active = cached is not None
                    if cached is None:
                        yield from stream_generate(
                            self.model,
                            self.processor,
                            formatted,
                            max_tokens=token_budget,
                            temperature=0.0,
                            top_p=0.95,
                            top_k=64,
                            **draft_kwargs,
                            **prefill_kwargs,
                        )
                        return
                    inputs, prefix_tokens = cached
                    with text_cache.embeddings(inputs) as inputs:
                        yield from stream_generate(
                            self.model,
                            self.processor,
                            formatted,
                            max_tokens=token_budget,
                            temperature=0.0,
                            top_p=0.95,
                            top_k=64,
                            **inputs,
                            **draft_kwargs,
                            **prefill_kwargs,
                        )
                except GenerationCancelled:
                    raise
                except Exception as error:
                    if cache_active and text_cache is not None:
                        self._text_prefix_cache = None
                        logger.exception("Text prefix cache decode failed; disabling the cache")
                        trace("text_prefix_cache_failed", error=type(error).__name__)
                        raise PrefixCacheError from error
                    if draft is None:
                        raise
                    self._draft_model = None
                    logger.exception("MTP text translation failed; disabling candidate")
                    trace("mtp_fallback", phase="translate", error=type(error).__name__)
                    raise MTPGenerationError from error

            stream = guarded_responses()
            pieces: list[str] = []
            tokens: list[int] = []
            latest_response: object | None = None
            last_progress = ""
            completed = False
            self._generation_cancelled = cancelled
            try:
                for response in stream:
                    if cancelled is not None and cancelled():
                        return None
                    if first_response_seconds is None:
                        first_response_seconds = time.monotonic() - started
                    latest_response = response
                    piece = getattr(response, "text", None)
                    if isinstance(piece, str):
                        pieces.append(piece)
                    token = getattr(response, "token", None)
                    if isinstance(token, int):
                        tokens.append(token)
                    if on_progress is not None:
                        partial = clean("".join(pieces))
                        if partial and partial != last_progress:
                            on_progress(f"{source}\n{tgt.strip()}: {partial}")
                            last_progress = partial
                completed = True
            except GenerationCancelled:
                return None
            finally:
                self._generation_cancelled = None
                if tokens:
                    self._save_hint("_translate_hint", utterance_id, tokens, completed=completed)
                if hint is not None:
                    hint.set_hint(())
                hint_counts = (
                    {f"hint_{key}": hint.stats[key] - hint_before[key] for key in hint_before}
                    if hint is not None else {}
                )
                elapsed = time.monotonic() - started
                after = _mtp_counters(draft) if draft is not None else counters_before
                trace(
                    "translate_decode",
                    mtp=draft is not None,
                    priority=priority,
                    prefill_chunk=prefill_kwargs.get("prefill_step_size"),
                    prefix_tokens=prefix_tokens,
                    token_budget=token_budget,
                    elapsed_seconds=elapsed,
                    first_response_seconds=first_response_seconds,
                    prompt_tokens=getattr(latest_response, "prompt_tokens", None),
                    prompt_tps=getattr(latest_response, "prompt_tps", None),
                    generation_tokens=getattr(latest_response, "generation_tokens", None),
                    generation_tps=getattr(latest_response, "generation_tps", None),
                    finish_reason=getattr(latest_response, "finish_reason", None),
                    rounds=after[0] - counters_before[0],
                    accepted=after[1] - counters_before[1],
                    drafted=after[2] - counters_before[2],
                    **hint_counts,
                )
                close = getattr(stream, "close", None)
                if callable(close):
                    close()

            translation = clean("".join(pieces))
            truncated = _generation_was_truncated(latest_response, token_budget)
            complete = bool(translation and not truncated)
            if complete and record_cache and cache is not None:
                if len(cache) >= TRANSLATE_CACHE_MAX:
                    cache.pop(next(iter(cache)))
                cache[cache_key] = (translation, list(tokens))
            return ASTResult(source, translation, complete, truncated)

        def attempt(token_budget: int) -> ASTResult | None:
            for _ in range(2):
                try:
                    return generate_once(token_budget)
                except (MTPGenerationError, PrefixCacheError):
                    pass
            return generate_once(token_budget)

        result = attempt(max_tokens)
        if result is None:
            return None, False
        if priority == "final" and result.truncated:
            retry_budget = min(768, max_tokens * 2)
            if retry_budget > max_tokens:
                result = attempt(retry_budget)
                if result is None:
                    return None, False
        if not result.translation and not result.truncated:
            return _USE_GEMMA, False
        return result, False

    def ast(
        self,
        audio_f32_16k: np.ndarray,
        src: str,
        tgt: str,
        prior_context: list[tuple[str, str]],
        custom_vocab: list[str] | None = None,
        code_switching_enabled: bool = False,
        max_tokens: int = 256,
        priority: Literal["partial", "final"] = "final",
        cancelled: Callable[[], bool] | None = None,
        on_progress: Callable[[str], None] | None = None,
        utterance_id: int | None = None,
    ) -> ASTResult | None:
        audio_f32_16k = np.asarray(audio_f32_16k, dtype=np.float32).reshape(-1)
        if audio_f32_16k.shape[0] > AST_MAX_AUDIO_SECONDS * 16_000:
            raise ValueError(
                f"Gemma AST audio exceeds the {AST_MAX_AUDIO_SECONDS}-second clip limit"
            )

        if self._should_use_parakeet(src, priority, code_switching_enabled):
            transcribed = self._parakeet_and_translate(
                audio_f32_16k,
                src,
                tgt,
                custom_vocab,
                max_tokens,
                priority,
                cancelled,
                on_progress,
                utterance_id,
            )
            if transcribed is not _USE_GEMMA:
                return transcribed

        return self._ast_gemma_audio(
            audio_f32_16k,
            src,
            tgt,
            prior_context,
            custom_vocab,
            code_switching_enabled,
            max_tokens,
            priority,
            cancelled,
            on_progress,
            utterance_id,
        )

    def _ast_gemma_audio(
        self,
        audio_f32_16k: np.ndarray,
        src: str,
        tgt: str,
        prior_context: list[tuple[str, str]],
        custom_vocab: list[str] | None = None,
        code_switching_enabled: bool = False,
        max_tokens: int = 256,
        priority: Literal["partial", "final"] = "final",
        cancelled: Callable[[], bool] | None = None,
        on_progress: Callable[[str], None] | None = None,
        utterance_id: int | None = None,
    ) -> ASTResult | None:
        from mlx_vlm import stream_generate
        from mlx_vlm.prompt_utils import apply_chat_template

        fd, wav_path_raw = tempfile.mkstemp(
            suffix=".wav",
            prefix="ast-",
            dir=self._temp_wav_root,
        )
        os.close(fd)
        wav_path = Path(wav_path_raw)

        try:
            sf.write(wav_path, audio_f32_16k, 16_000, subtype="FLOAT")
            prompt_text = AST_PROMPT.format(src=src, tgt=tgt)
            if custom_vocab:
                vocabulary = [" ".join(item.split()) for item in custom_vocab if item.strip()]
                vocabulary = vocabulary[:12]
                prompt_text = (
                    f"Possible names or terms include: {', '.join(vocabulary)}. "
                    "Use a listed term only when the audio supports it; do not insert one "
                    "because it appears in this list.\n\n"
                    + prompt_text
                )
            if code_switching_enabled:
                prompt_text = (
                    f"Speaker may code-switch between {src} and {tgt}; "
                    f"transcribe in the spoken language, translate to {tgt}.\n\n"
                    + prompt_text
                )
            earlier = " ".join(" ".join(original.split()) for original, _ in prior_context)
            if earlier.strip():
                # Source text only, bounded; the audio remains the sole thing to transcribe.
                prompt_text = (
                    f"Earlier speech, for context only (already transcribed; do not repeat "
                    f"it): \"{earlier[-AST_SOURCE_CONTEXT_CHARS:].strip()}\"\n\n"
                    + prompt_text
                )
            # mlx-vlm renders prompt text before the audio placeholder; do not hand-roll templates.
            formatted = apply_chat_template(
                self.processor,
                self.config,
                prompt_text,
                num_audios=1,
            )
            def generate_once(token_budget: int) -> ASTResult | None:
                if cancelled is not None and cancelled():
                    return None
                draft = getattr(self, "_draft_model", None)
                draft_kwargs = {}
                counters_before = (0, 0, 0)
                hint = getattr(self, "_hint_draft", None) if draft is not None else None
                hint_before = dict(hint.stats) if hint is not None else {}
                if hint is not None:
                    hint.set_hint(self._get_hint("_ast_hint", utterance_id))
                if draft is not None:
                    draft_kwargs = dict(draft_model=draft, draft_kind="mtp", draft_block_size=MTP_BLOCK_SIZE)
                    counters_before = _mtp_counters(draft)
                started = time.monotonic()
                first_response_seconds = None
                prefill_kwargs = {}
                if CANCELLABLE_PREFILL_CHUNK and cancelled is not None:
                    prefill_kwargs = dict(prefill_step_size=CANCELLABLE_PREFILL_CHUNK)
                prefix_tokens = None
                def guarded_responses():
                    nonlocal prefix_tokens
                    cached = None
                    prefix_cache = getattr(self, "_prefix_cache", None)
                    try:
                        if prefix_cache is not None:
                            cached = prefix_cache.prepare(self.processor, formatted, str(wav_path))
                        if cached is None:
                            yield from stream_generate(
                                self.model,
                                self.processor,
                                formatted,
                                audio=[str(wav_path)],
                                max_tokens=token_budget,
                                temperature=0.0,
                                top_p=0.95,
                                top_k=64,
                                **draft_kwargs,
                                **prefill_kwargs,
                            )
                            return
                        inputs, prefix_tokens = cached
                        with prefix_cache.embeddings(inputs) as inputs:
                            yield from stream_generate(
                                self.model,
                                self.processor,
                                formatted,
                                max_tokens=token_budget,
                                temperature=0.0,
                                top_p=0.95,
                                top_k=64,
                                **inputs,
                                **draft_kwargs,
                                **prefill_kwargs,
                            )
                    except GenerationCancelled:
                        raise
                    except Exception as error:
                        if prefix_cache is not None:
                            # A cache fault must not cost the caption or MTP.
                            self._prefix_cache = None
                            logger.exception("Prefix cache decode failed; disabling the cache")
                            trace("prefix_cache_failed", error=type(error).__name__)
                            raise PrefixCacheError from error
                        if draft is None:
                            raise
                        # Restart with fresh target caches, never combine hypotheses.
                        self._draft_model = None
                        logger.exception("MTP audio generation failed; disabling candidate")
                        trace("mtp_fallback", phase="generate", error=type(error).__name__)
                        raise MTPGenerationError from error
                stream = guarded_responses()
                pieces: list[str] = []
                tokens: list[int] = []
                latest_response: object | None = None
                last_progress_text = ""
                completed = False
                self._generation_cancelled = cancelled
                try:
                    for response in stream:
                        if cancelled is not None and cancelled():
                            return None
                        if first_response_seconds is None:
                            first_response_seconds = time.monotonic() - started
                        latest_response = response
                        piece = getattr(response, "text", None)
                        if isinstance(piece, str):
                            pieces.append(piece)
                        token = getattr(response, "token", None)
                        if isinstance(token, int):
                            tokens.append(token)
                        output = "".join(pieces)
                        if output and on_progress is not None:
                            progress_text = _streaming_ast_progress_text(output, tgt, src)
                            if progress_text and progress_text != last_progress_text:
                                on_progress(progress_text)
                                last_progress_text = progress_text
                    completed = True
                except GenerationCancelled:
                    return None
                finally:
                    self._generation_cancelled = None
                    if tokens:
                        self._save_hint("_ast_hint", utterance_id, tokens, completed=completed)
                    if hint is not None:
                        hint.set_hint(())
                    hint_counts = (
                        {f"hint_{key}": hint.stats[key] - hint_before[key] for key in hint_before}
                        if hint is not None else {}
                    )
                    elapsed = time.monotonic() - started
                    after = _mtp_counters(draft) if draft is not None else counters_before
                    trace("ast_decode", mtp=draft is not None, priority=priority,
                          prefill_chunk=prefill_kwargs.get("prefill_step_size"),
                          prefix_tokens=prefix_tokens,
                          token_budget=token_budget, elapsed_seconds=elapsed,
                          first_response_seconds=first_response_seconds,
                          prompt_tokens=getattr(latest_response, "prompt_tokens", None),
                          prompt_tps=getattr(latest_response, "prompt_tps", None),
                          generation_tokens=getattr(latest_response, "generation_tokens", None),
                          generation_tps=getattr(latest_response, "generation_tps", None),
                          finish_reason=getattr(latest_response, "finish_reason", None),
                          rounds=after[0]-counters_before[0],
                          accepted=after[1]-counters_before[1], drafted=after[2]-counters_before[2],
                          **hint_counts)
                    close = getattr(stream, "close", None)
                    if callable(close):
                        close()

                output = "".join(pieces)
                original, translation = _parse_ast_response(output, tgt, src)
                truncated = _generation_was_truncated(latest_response, token_budget)
                complete = bool(original and translation and not truncated)
                return ASTResult(original, translation, complete, truncated)

            def attempt(token_budget: int) -> ASTResult | None:
                # Each failure kind switches itself off, so this ends uncached and without MTP.
                for _ in range(2):
                    try:
                        return generate_once(token_budget)
                    except (MTPGenerationError, PrefixCacheError):
                        pass
                return generate_once(token_budget)

            result = attempt(max_tokens)
            if result is None:
                return None
            # Decoding is greedy, so only a truncated final can come out different.
            if priority == "final" and result.truncated:
                retry_budget = min(768, max_tokens * 2)
                if retry_budget > max_tokens:
                    result = attempt(retry_budget)
            return result
        finally:
            _safe_unlink(wav_path)

    def polish(self, text: str, max_tokens: int = 256) -> str:
        from mlx_vlm import generate
        from mlx_vlm.prompt_utils import apply_chat_template

        prompt = POLISH_PROMPT.format(text=text)
        formatted = apply_chat_template(self.processor, self.config, prompt, num_audios=0)
        out = _generation_text(
            generate(
                self.model,
                self.processor,
                formatted,
                max_tokens=max_tokens,
                temperature=0.0,
                top_p=0.95,
                top_k=64,
                verbose=False,
            )
        )
        return out.strip()


    def clear_caches(self) -> None:
        import gc

        gc.collect()
        try:
            import mlx.core as mx

            mx.metal.clear_cache()
        except Exception:
            return


def _generation_text(result: object) -> str:
    if isinstance(result, str):
        return result
    text = getattr(result, "text", None)
    if isinstance(text, str):
        return text
    return str(result)


def _generation_was_truncated(result: object | None, max_tokens: int) -> bool:
    if result is None:
        return False
    finish_reason = getattr(result, "finish_reason", None)
    if isinstance(finish_reason, str):
        normalized_reason = finish_reason.casefold()
        if normalized_reason in {"length", "max_tokens", "token_limit"}:
            return True
        if normalized_reason == "stop":
            return False
    generated = getattr(result, "generation_tokens", None)
    return isinstance(generated, int) and generated >= max_tokens


def _parse_ast_response(
    response: str,
    target_language: str,
    source_language: str | None = None,
    *,
    streaming: bool = False,
) -> tuple[str, str]:
    """Parse Gemma's source-first output across minor label/markdown variations.

    ``streaming`` is reserved for in-flight model output.  A short trailing
    line such as ``S`` is ambiguous in a finalized transcript, so the default
    parser preserves it as spoken text.  The streaming caller can opt into
    treating that line as the beginning of the requested target-language
    label because the AST prompt has already established the source/label
    boundary.
    """
    text = response.replace("\r\n", "\n").replace("\r", "\n").strip()
    for marker in ("<turn|>", "</s>", "<|end_of_turn|>"):
        text = text.replace(marker, "")
    lines = text.strip().splitlines()
    target = re.escape(target_language.strip())
    label = re.compile(
        rf"^\s*(?:[-*]\s*)?(?:\*{{1,2}}|__)?\s*"
        rf"(?:translation\s*\(\s*{target}\s*\)|{target})"
        rf"\s*(?:\*{{1,2}}|__)?\s*"
        rf"(?:(?::|：)\s*(?P<colon>.*)|\s+[-–—]\s+(?P<dash>.*))?\s*$",
        re.IGNORECASE,
    )
    for index, line in enumerate(lines):
        match = label.match(line)
        if match is None:
            continue
        # A bare target-language word at the end of a finalized response can
        # still be legitimate source text.  A colon/dash or a following line
        # makes the label unambiguous; streaming output is known to follow the
        # AST source-then-label contract, so it may accept the bare marker.
        has_separator = re.search(r"(?::|：)|\s+[-–—]\s+", line) is not None
        if index == 0 or (
            not streaming
            and not has_separator
            and index == len(lines) - 1
        ):
            continue
        source = "\n".join(lines[:index]).strip(" \n*`_")
        if source_language:
            source = re.sub(
                rf"^\s*(?:\*{{1,2}}|__)?\s*{re.escape(source_language.strip())}"
                rf"\s*(?:\*{{1,2}}|__)?\s*[:：-]\s*",
                "",
                source,
                count=1,
                flags=re.IGNORECASE,
            )
        first_translation_line = match.group("colon") or match.group("dash")
        translated_lines = (
            [first_translation_line]
            if first_translation_line and first_translation_line.strip()
            else []
        ) + lines[index + 1 :]
        translation = "\n".join(translated_lines).strip(" \n*`_")
        return source, translation

    if streaming and len(lines) > 1 and _is_partial_ast_label(
        lines[-1], target_language, allow_short=True
    ):
        lines = lines[:-1]
    source = "\n".join(lines).strip(" \n*`_")
    if source_language:
        source = re.sub(
            rf"^\s*(?:\*{{1,2}}|__)?\s*{re.escape(source_language.strip())}"
            rf"\s*(?:\*{{1,2}}|__)?\s*[:：-]\s*",
            "",
            source,
            count=1,
            flags=re.IGNORECASE,
        )
    return source, ""


def _is_partial_ast_label(
    line: str,
    target_language: str,
    *,
    allow_short: bool = False,
) -> bool:
    without_bullet = re.sub(r"^\s*[-*]\s*", "", line)
    candidate = re.sub(r"[\s*`_]", "", without_bullet).casefold()
    # A streamed markdown bullet/emphasis marker can arrive before the label.
    if not candidate:
        return allow_short and bool(line.strip())
    if not allow_short and len(candidate) < 3:
        return False
    target = re.sub(r"\s+", "", target_language).casefold()
    if not target:
        return False
    labels = (target, f"translation({target})")
    return any(label.startswith(candidate) for label in labels)


def _streaming_ast_progress_text(
    response: str,
    target_language: str,
    source_language: str | None = None,
) -> str:
    """Return progress text safe for the existing session parser.

    Gemma's AST prompt emits source text followed by a target-language label.
    While that label is still being generated, forwarding its first character
    would make the session treat it as source text.  Parse in streaming mode
    and put completed translations back into the canonical format expected by
    the session; source-only progress stays source-only.
    """

    original, translation = _parse_ast_response(
        response,
        target_language,
        source_language,
        streaming=True,
    )
    if translation:
        return f"{original}\n{target_language.strip()}: {translation}"
    return original


class InferenceTimeoutError(RuntimeError):
    pass


class WorkerProcessError(RuntimeError):
    pass


@dataclass(slots=True, frozen=True)
class WorkerStatusEvent:
    state: Literal["starting", "ready", "recovering", "failed"]
    message: str


@dataclass(order=True)
class _QueuedJob:
    priority: int
    sequence: int
    kind: Literal["ast", "polish", "maintenance"] = field(compare=False)
    future: asyncio.Future = field(compare=False)
    payload: dict = field(compare=False)
    enqueued_at: float = field(default_factory=time.monotonic, compare=False)
    on_progress: Callable[[str], Awaitable[None]] | None = field(default=None, compare=False)
    early: bool = field(default=False, compare=False)
    timing: dict | None = field(default=None, compare=False)


class MLXWorkerService:
    """Async facade around one synchronous MLXWorker and one Metal context."""

    def __init__(self) -> None:
        self._queue: asyncio.PriorityQueue[_QueuedJob] = asyncio.PriorityQueue()
        self._sequence = itertools.count()
        self._runner: asyncio.Task | None = None
        self._sweeper: asyncio.Task | None = None
        self._start_lock = asyncio.Lock()
        self._started = False
        self._closed = asyncio.Event()
        self._temp_wav_root = TEMP_WAV_ROOT / f"gemma-{os.getpid()}"
        self._process: mp.Process | None = None
        self._request_queue: mp.Queue | None = None
        self._response_queue: mp.Queue | None = None
        self._active_job_kind: Literal["ast", "polish", "maintenance"] | None = None
        self._queued_partial_jobs: dict[int, _QueuedJob] = {}
        self._final_utterance_ids: set[int] = set()
        self._early_jobs: dict[int, _QueuedJob] = {}
        self._mp_context = mp.get_context("spawn")
        self._cancelled_job_id = self._mp_context.Value("q", -1)
        self._cancel_requested_at: dict[int, float] = {}
        self._active_job: _QueuedJob | None = None
        self._status = WorkerStatusEvent(state="starting", message="Loading Gemma model worker")
        self._status_listeners: set[Callable[[WorkerStatusEvent], Awaitable[None]]] = set()

    async def start(self) -> None:
        async with self._start_lock:
            if self._started:
                return
            self._closed.clear()
            self._temp_wav_root.mkdir(parents=True, exist_ok=True)
            await asyncio.to_thread(
                sweep_stale_temp_wavs, self._temp_wav_root, TEMP_WAV_STALE_SECONDS
            )
            try:
                await self._start_worker_process()
            except Exception as exc:
                await self._emit_status(
                    WorkerStatusEvent(state="failed", message=f"Model worker failed to start: {exc}")
                )
                raise
            self._runner = asyncio.create_task(self._run(), name="mlx-worker-queue")
            self._sweeper = asyncio.create_task(
                self._run_temp_wav_sweeper(), name="mlx-temp-wav-sweeper"
            )
            self._started = True

    async def stop(self) -> None:
        # Idle unloading must not tear down a worker while start() is loading it.
        async with self._start_lock:
            await self._stop()

    async def _stop(self) -> None:
        self._closed.set()
        if self._sweeper:
            self._sweeper.cancel()
            try:
                await self._sweeper
            except asyncio.CancelledError:
                pass
        if self._runner:
            self._runner.cancel()
            try:
                await self._runner
            except asyncio.CancelledError:
                pass
        await self._stop_worker_process(force=True)
        await asyncio.to_thread(sweep_stale_temp_wavs, self._temp_wav_root, 0)
        self._started = False

    async def submit_ast(
        self,
        *,
        priority: Literal["partial", "final"],
        utterance_id: int | None,
        audio_f32_16k: np.ndarray,
        src: str,
        tgt: str,
        prior_context: list[tuple[str, str]],
        custom_vocab: list[str],
        code_switching_enabled: bool,
        max_tokens: int,
        on_progress: Callable[[str], Awaitable[None]] | None = None,
        early: bool = False,
        timing: dict | None = None,
    ) -> ASTResult | None:
        """Queue one decode. An early final is a final decode started in a pause
        before the commit; it stays cancellable until the session claims it.
        If the decode runs, `timing` gets its queue and inference seconds."""
        loop = asyncio.get_running_loop()
        future: asyncio.Future = loop.create_future()
        job = _QueuedJob(
            priority=1 if priority == "partial" else 0,
            sequence=next(self._sequence),
            kind="ast",
            future=future,
            on_progress=on_progress,
            early=early,
            timing=timing,
            payload={
                "priority": priority,
                "utterance_id": utterance_id,
                "audio_f32_16k": audio_f32_16k,
                "src": src,
                "tgt": tgt,
                "prior_context": prior_context,
                "custom_vocab": custom_vocab,
                "code_switching_enabled": code_switching_enabled,
                "max_tokens": max_tokens,
            },
        )
        if utterance_id is not None:
            previous = self._queued_partial_jobs.get(utterance_id)
            if priority == "partial":
                if utterance_id in self._final_utterance_ids:
                    future.set_result(None)
                    return await future
                if previous is not None and not previous.future.done():
                    previous.future.set_result(None)
                self._queued_partial_jobs[utterance_id] = job
            elif early:
                # Its audio contains any queued preview's audio. A running preview
                # finishes: if speech resumes, its text is all the screen gets.
                if previous is not None:
                    self._queued_partial_jobs.pop(utterance_id, None)
                    if not previous.future.done():
                        previous.future.set_result(None)
                self._early_jobs[utterance_id] = job
            else:
                self._final_utterance_ids.add(utterance_id)
                if previous is not None:
                    self._queued_partial_jobs.pop(utterance_id, None)
                    if not previous.future.done():
                        previous.future.set_result(None)
        await self._queue.put(job)
        try:
            return await future
        finally:
            if utterance_id is not None and self._early_jobs.get(utterance_id) is job:
                del self._early_jobs[utterance_id]

    async def submit_polish(self, text: str) -> str:
        loop = asyncio.get_running_loop()
        future: asyncio.Future = loop.create_future()
        await self._queue.put(
            _QueuedJob(
                priority=20,
                sequence=next(self._sequence),
                kind="polish",
                future=future,
                payload={"text": text},
            )
        )
        return await future

    def finish_partials(self, utterance_id: int) -> None:
        """Retire queued previews immediately when audio commits, before final ASR finishes."""
        self._final_utterance_ids.add(utterance_id)
        active = self._active_job
        if (active is not None and active.kind == "ast"
                and active.payload.get("priority") == "partial"
                and active.payload.get("utterance_id") == utterance_id):
            self._cancelled_job_id.value = active.sequence
            self._cancel_requested_at.setdefault(active.sequence, time.monotonic())
        job = self._queued_partial_jobs.pop(utterance_id, None)
        if job is not None and not job.future.done():
            job.future.set_result(None)

    def cancel_early_final(self, utterance_id: int) -> None:
        """Drop an early final when speech resumes or the commit has other audio."""
        job = self._early_jobs.pop(utterance_id, None)
        if job is None:
            return
        if self._active_job is job:
            self._cancelled_job_id.value = job.sequence
            self._cancel_requested_at.setdefault(job.sequence, time.monotonic())
        elif not job.future.done():
            job.future.set_result(None)

    async def submit_maintenance(self) -> None:
        loop = asyncio.get_running_loop()
        future: asyncio.Future = loop.create_future()
        await self._queue.put(
            _QueuedJob(
                priority=30,
                sequence=next(self._sequence),
                kind="maintenance",
                future=future,
                payload={},
            )
        )
        await future

    async def add_status_listener(
        self, listener: Callable[[WorkerStatusEvent], Awaitable[None]]
    ) -> None:
        self._status_listeners.add(listener)
        await listener(self._status)

    def remove_status_listener(
        self, listener: Callable[[WorkerStatusEvent], Awaitable[None]]
    ) -> None:
        self._status_listeners.discard(listener)

    @property
    def status(self) -> WorkerStatusEvent:
        return self._status

    @property
    def is_busy_or_backlogged(self) -> bool:
        return self._active_job_kind is not None or self._queue.qsize() > 0

    async def _run(self) -> None:
        while not self._closed.is_set():
            job = await self._queue.get()
            try:
                if job.future.done():
                    continue
                if self._should_skip_job(job):
                    if not job.future.done():
                        job.future.set_result(None)
                    continue
                self._active_job_kind = job.kind
                self._active_job = job
                trace("worker_dispatch", utterance=job.payload.get("utterance_id"), priority=job.payload.get("priority"), queue_seconds=time.monotonic()-job.enqueued_at, queue_depth=self._queue.qsize(), kind=job.kind)
                dispatched_at = time.monotonic()
                result = await self._execute_job(job)
                finished_at = time.monotonic()
                trace("worker_complete", utterance=job.payload.get("utterance_id"), priority=job.payload.get("priority"), inference_seconds=finished_at-dispatched_at, kind=job.kind)
                if job.timing is not None:
                    job.timing.update(queue_seconds=dispatched_at - job.enqueued_at,
                                      inference_seconds=finished_at - dispatched_at)
                requested_at = self._cancel_requested_at.pop(job.sequence, None)
                if requested_at is not None:
                    # How long a cancelled job kept the worker after the cancel.
                    trace("worker_cancel_free", utterance=job.payload.get("utterance_id"),
                          priority=job.payload.get("priority"), seconds=finished_at - requested_at,
                          cancelled_result=result is None)
                if finished_at - job.enqueued_at >= 1.0:
                    logger.warning(
                        "slow_inference engine=gemma priority=%s utterance_id=%s queue_seconds=%.3f inference_seconds=%.3f",
                        job.payload.get("priority"), job.payload.get("utterance_id"),
                        dispatched_at - job.enqueued_at, finished_at - dispatched_at,
                    )
                if not job.future.cancelled():
                    job.future.set_result(result)
            except Exception as exc:
                if not job.future.cancelled():
                    job.future.set_exception(exc)
            finally:
                self._active_job_kind = None
                self._active_job = None
                self._queue.task_done()

    def _should_skip_job(self, job: _QueuedJob) -> bool:
        if job.payload.get("priority") != "partial":
            return False
        utterance_id = job.payload.get("utterance_id")
        if not isinstance(utterance_id, int):
            return False
        if utterance_id in self._final_utterance_ids:
            return True
        if job.kind == "ast":
            queued_job = self._queued_partial_jobs.get(utterance_id)
            queued_jobs = self._queued_partial_jobs
        else:
            return False
        if queued_job is None:
            return False
        if queued_job.sequence != job.sequence:
            return True
        queued_jobs.pop(utterance_id, None)
        return False

    async def _run_temp_wav_sweeper(self) -> None:
        while not self._closed.is_set():
            await asyncio.to_thread(
                sweep_stale_temp_wavs,
                self._temp_wav_root,
                TEMP_WAV_STALE_SECONDS,
            )
            try:
                await asyncio.wait_for(
                    self._closed.wait(),
                    timeout=TEMP_WAV_SWEEP_INTERVAL_SECONDS,
                )
            except asyncio.TimeoutError:
                continue

    async def _execute_job(self, job: _QueuedJob) -> object:
        timeout_seconds = self._job_timeout_seconds(job)
        try:
            return await self._dispatch_job(job, timeout_seconds)
        except InferenceTimeoutError:
            await self._recover_worker(
                f"{job.kind.upper()} timed out after {timeout_seconds:.1f}s; reloading model worker"
            )
            raise
        except WorkerProcessError as exc:
            recovered = await self._recover_worker(
                f"Model worker crashed during {job.kind}; reloading once"
            )
            if recovered:
                return await self._dispatch_job(job, timeout_seconds)
            raise RuntimeError(f"Inference failed after worker recovery attempt: {exc}") from exc

    async def _dispatch_job(self, job: _QueuedJob, timeout_seconds: float) -> object:
        if self._request_queue is None or self._response_queue is None or self._process is None:
            raise WorkerProcessError("MLX worker process is not started")
        if not self._process.is_alive():
            raise WorkerProcessError("MLX worker process exited unexpectedly")

        payload = job.payload
        request = {
            "job_id": job.sequence,
            "kind": job.kind,
            "cancellable": (
                job.kind == "ast"
                and (job.payload.get("priority") == "partial" or job.early)
            ),
            "payload": payload,
        }
        await asyncio.to_thread(self._request_queue.put, request)
        response = await self._wait_for_worker_response(job, timeout_seconds)

        if response.get("type") == "result" and response.get("job_id") == job.sequence:
            return response["result"]
        if response.get("type") == "fatal" and response.get("job_id") == job.sequence:
            await self._stop_worker_process(force=True)
            raise WorkerProcessError(response.get("error", "Unknown worker error"))
        raise WorkerProcessError(f"Unexpected worker response: {response!r}")

    async def _wait_for_worker_response(
        self,
        job: _QueuedJob,
        timeout_seconds: float,
    ) -> dict:
        if self._response_queue is None or self._process is None:
            raise WorkerProcessError("MLX worker process is not started")

        deadline = time.monotonic() + timeout_seconds
        while True:
            if not self._process.is_alive():
                raise WorkerProcessError("MLX worker process exited unexpectedly")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                await self._stop_worker_process(force=True)
                raise InferenceTimeoutError(
                    f"{job.kind.upper()} timed out after {timeout_seconds:.1f}s"
                )
            try:
                response = await asyncio.to_thread(
                    self._response_queue.get,
                    True,
                    min(0.25, remaining),
                )
                if response.get("type") == "progress" and response.get("job_id") == job.sequence:
                    if job.on_progress is not None:
                        # Publishing waits on the app reading its socket. A busy
                        # app is not a stuck model: don't charge that wait to the
                        # decode, or it times out and forces a full model reload.
                        published_at = time.monotonic()
                        await job.on_progress(response["text"])
                        deadline += time.monotonic() - published_at
                    continue
                return response
            except queue.Empty:
                continue

    async def _recover_worker(self, message: str) -> bool:
        if self._closed.is_set():
            return False
        await self._emit_status(WorkerStatusEvent(state="recovering", message=message))
        await self._stop_worker_process(force=True)
        if MLX_WORKER_RECOVERY_BACKOFF_SECONDS:
            await asyncio.sleep(MLX_WORKER_RECOVERY_BACKOFF_SECONDS)
        try:
            await self._start_worker_process()
            return True
        except Exception as exc:
            await self._emit_status(
                WorkerStatusEvent(state="failed", message=f"Model worker recovery failed: {exc}")
            )
            return False

    async def _start_worker_process(self) -> None:
        await self._emit_status(WorkerStatusEvent(state="starting", message="Loading Gemma model worker"))
        request_queue: mp.Queue = self._mp_context.Queue()
        response_queue: mp.Queue = self._mp_context.Queue()
        process = self._mp_context.Process(
            target=_worker_process_main,
            args=(request_queue, response_queue, str(self._temp_wav_root), self._cancelled_job_id),
            daemon=True,
        )
        process.start()
        self._process = process
        self._request_queue = request_queue
        self._response_queue = response_queue
        try:
            deadline = time.monotonic() + MLX_WORKER_START_TIMEOUT_SECONDS
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise RuntimeError(
                        f"Timed out loading MLX worker after {MLX_WORKER_START_TIMEOUT_SECONDS:.1f}s"
                    )
                try:
                    response = await asyncio.to_thread(
                        response_queue.get, True, min(0.25, remaining)
                    )
                    break
                except queue.Empty:
                    if not process.is_alive():
                        raise RuntimeError("MLX worker exited while loading")
            if response.get("type") != "ready":
                raise RuntimeError(response.get("error", "MLX worker failed to report ready"))
            await self._emit_status(WorkerStatusEvent(state="ready", message="Model worker ready"))
        except BaseException:
            # Disconnect cancels session warmup. Reap its child before another
            # start can replace our only process/queue references.
            await self._stop_worker_process(force=True)
            raise

    async def _stop_worker_process(self, force: bool) -> None:
        process = self._process
        request_queue = self._request_queue
        response_queue = self._response_queue
        self._process = None
        self._request_queue = None
        self._response_queue = None

        if process is None:
            return

        if request_queue is not None and not force:
            try:
                await asyncio.to_thread(request_queue.put, None)
            except Exception:
                pass

        await asyncio.to_thread(process.join, 1.0)
        if process.is_alive():
            process.terminate()
            await asyncio.to_thread(process.join, 2.0)
        if process.is_alive():
            process.kill()
            await asyncio.to_thread(process.join, 2.0)

        for ipc_queue in (request_queue, response_queue):
            if ipc_queue is None:
                continue
            try:
                ipc_queue.close()
                ipc_queue.join_thread()
            except Exception:
                pass

    async def _emit_status(self, event: WorkerStatusEvent) -> None:
        self._status = event
        if not self._status_listeners:
            return
        results = await asyncio.gather(
            *(listener(event) for listener in list(self._status_listeners)),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, Exception):
                continue

    def _job_timeout_seconds(self, job: _QueuedJob) -> float:
        if job.kind == "maintenance":
            return MAINTENANCE_TIMEOUT_SECONDS
        if job.kind == "polish":
            return POLISH_TIMEOUT_SECONDS
        if job.kind == "ast" and job.payload.get("priority") == "partial":
            return PARTIAL_TIMEOUT_SECONDS
        return FINAL_TIMEOUT_SECONDS


def _worker_process_main(
    request_queue: mp.Queue,
    response_queue: mp.Queue,
    temp_wav_root: str,
    cancelled_job_id,
) -> None:
    try:
        worker = MLXWorker(Path(temp_wav_root))
    except Exception:
        response_queue.put({"type": "fatal", "error": traceback.format_exc()})
        return

    response_queue.put({"type": "ready"})

    while True:
        try:
            request = request_queue.get()
        except (EOFError, KeyboardInterrupt):
            return
        if request is None:
            return

        job_id = request["job_id"]
        try:
            if request["kind"] == "ast":
                cancelled = (
                    (lambda: cancelled_job_id.value == job_id)
                    if request.get("cancellable") else None
                )
                result = worker.ast(
                    **request["payload"],
                    cancelled=cancelled,
                    on_progress=lambda text: response_queue.put(
                        {"type": "progress", "job_id": job_id, "text": text}
                    ),
                )
            elif request["kind"] == "maintenance":
                result = worker.clear_caches()
            elif request["kind"] == "polish":
                result = worker.polish(**request["payload"])
            else:
                raise ValueError(f"Unknown worker job: {request["kind"]}")
        except Exception:
            response_queue.put(
                {
                    "type": "fatal",
                    "job_id": job_id,
                    "error": traceback.format_exc(),
                }
            )
            return

        response_queue.put({"type": "result", "job_id": job_id, "result": result})


def sweep_stale_temp_wavs(temp_wav_root: Path, stale_after_seconds: float) -> int:
    temp_wav_root.mkdir(parents=True, exist_ok=True)
    now = time.time()
    removed = 0
    for wav_path in temp_wav_root.glob("*.wav"):
        try:
            age_seconds = now - wav_path.stat().st_mtime
        except FileNotFoundError:
            continue
        if age_seconds < stale_after_seconds:
            continue
        _safe_unlink(wav_path)
        removed += 1
    return removed


def _safe_unlink(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        return
