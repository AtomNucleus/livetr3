"""In-memory Parakeet ASR + accelerated Gemma text translation tests."""
from contextlib import contextmanager
from types import SimpleNamespace
import sys

import numpy as np
import pytest

import mlx_worker
from mlx_worker import ASTResult
from test_ast_streaming import _patch_mlx, _worker


class FakeParakeet:
    def __init__(self, outputs):
        self.outputs = list(outputs)
        self.calls = 0
        self.preprocessor_config = object()

    def generate(self, mel):
        self.calls += 1
        text = self.outputs.pop(0) if len(self.outputs) > 1 else self.outputs[0]
        if isinstance(text, Exception):
            raise text
        return [SimpleNamespace(text=text)]


class FakeHint:
    def __init__(self):
        self.seen = []
        self.stats = {"rounds": 0, "accepted": 0, "drafted": 0}

    def set_hint(self, tokens):
        self.seen.append(tuple(tokens))


class FakeTextCache:
    def __init__(self, fail=False):
        self.fail = fail
        self.calls = []

    def prepare(self, processor, formatted, prefix_text):
        self.calls.append((formatted, prefix_text))
        if self.fail:
            raise RuntimeError("text cache broke")
        return {"input_ids": "text_suffix", "prompt_cache": ["pc"], "_prefix_embedding": None}, 23

    @contextmanager
    def embeddings(self, kwargs):
        kwargs.pop("_prefix_embedding", None)
        yield kwargs


@pytest.fixture
def fake_logmel(monkeypatch):
    import types

    mod = types.ModuleType("parakeet_mlx")
    audio_mod = types.ModuleType("parakeet_mlx.audio")
    audio_mod.get_logmel = lambda arr, cfg: arr
    mod.audio = audio_mod
    monkeypatch.setitem(sys.modules, "parakeet_mlx", mod)
    monkeypatch.setitem(sys.modules, "parakeet_mlx.audio", audio_mod)


def _setup_worker(monkeypatch, tmp_path, parakeet_outputs, responses):
    _patch_mlx(monkeypatch, responses)
    sys.modules["mlx_vlm.prompt_utils"].apply_chat_template = (
        lambda processor, config, prompt, **kwargs: f"<bos>{prompt}<eos>"
    )
    worker = _worker(tmp_path)
    worker._parakeet = FakeParakeet(parakeet_outputs)
    worker._translate_cache = {}
    worker._ast_hint = (None, [])
    worker._translate_hint = (None, [])
    return worker


def test_parakeet_uses_in_memory_asr_mtp_text_cache_and_exact_source_cache(
    monkeypatch, tmp_path, fake_logmel
):
    calls = []
    responses = [
        SimpleNamespace(text="La gracia", token=10, generation_tokens=1, finish_reason=None),
        SimpleNamespace(text=" de Dios.", token=20, generation_tokens=2, finish_reason="stop"),
    ]
    worker = _setup_worker(monkeypatch, tmp_path, ["The grace of God."], [])
    worker._draft_model = object()
    worker._hint_draft = FakeHint()
    worker._text_prefix_cache = FakeTextCache()

    def stream_generate(*args, **kwargs):
        calls.append(kwargs)
        yield from responses

    sys.modules["mlx_vlm"].stream_generate = stream_generate
    monkeypatch.setattr(mlx_worker, "PARAKEET_ASR", "all")

    progress = []
    r1 = worker.ast(
        np.ones(16000, dtype=np.float32), "English", "Spanish", [],
        priority="partial", utterance_id=7, on_progress=progress.append,
    )
    assert r1 == ASTResult("The grace of God.", "La gracia de Dios.", True, False)
    assert len(calls) == 1
    assert calls[0]["draft_model"] is worker._draft_model
    assert calls[0]["input_ids"] == "text_suffix"
    assert "audio" not in calls[0]
    assert progress[-1] == "The grace of God.\nSpanish: La gracia de Dios."
    # No temp WAV files created on the Parakeet path.
    assert list(tmp_path.glob("*.wav")) == []

    # Same source on final hits exact-source cache (0 Gemma calls!).
    r2 = worker.ast(
        np.ones(16000, dtype=np.float32), "English", "Spanish", [],
        priority="final", utterance_id=7,
    )
    assert r2 == ASTResult("The grace of God.", "La gracia de Dios.", True, False)
    assert len(calls) == 1


def test_hints_are_utterance_scoped_and_saved_on_cancel(monkeypatch, tmp_path, fake_logmel):
    worker = _setup_worker(
        monkeypatch, tmp_path,
        ["The grace", "The grace of God.", "Next sentence."],
        [],
    )
    worker._draft_model = object()
    hint = worker._hint_draft = FakeHint()
    monkeypatch.setattr(mlx_worker, "PARAKEET_ASR", "all")

    cancel_now = [False]

    def stream_generate(*args, **kwargs):
        yield SimpleNamespace(text="La ", token=11, generation_tokens=1, finish_reason=None)
        yield SimpleNamespace(text="gracia", token=12, generation_tokens=2, finish_reason=None)
        if cancel_now[0]:
            raise mlx_worker.GenerationCancelled
        yield SimpleNamespace(text=" de Dios.", token=13, generation_tokens=3, finish_reason="stop")

    sys.modules["mlx_vlm"].stream_generate = stream_generate

    # Cancelled partial on utterance 1 still saves tokens [11, 12] for utterance 1.
    cancel_now[0] = True
    assert worker.ast(
        np.ones(16000, dtype=np.float32), "English", "Spanish", [],
        priority="partial", utterance_id=1, cancelled=lambda: False,
    ) is None

    # Final on utterance 1 receives [11, 12] as hint.
    cancel_now[0] = False
    res1 = worker.ast(
        np.ones(16000, dtype=np.float32), "English", "Spanish", [],
        priority="final", utterance_id=1,
    )
    assert res1.complete
    assert (11, 12) in hint.seen

    # New utterance 2 gets empty hint (no bleed from utterance 1).
    hint.seen.clear()
    res2 = worker.ast(
        np.ones(16000, dtype=np.float32), "English", "Spanish", [],
        priority="partial", utterance_id=2,
    )
    assert res2.complete
    assert hint.seen[0] == ()


def test_parakeet_same_language_and_empty_audio_skip_gemma(monkeypatch, tmp_path, fake_logmel):
    gemma_calls = []
    worker = _setup_worker(monkeypatch, tmp_path, ["Hello world.", ""], [])
    sys.modules["mlx_vlm"].stream_generate = lambda *a, **k: gemma_calls.append(k) or iter(())
    monkeypatch.setattr(mlx_worker, "PARAKEET_ASR", "all")

    same = worker.ast(np.ones(16000, dtype=np.float32), "English", "English", [], priority="final")
    assert same == ASTResult("Hello world.", "Hello world.", True, False)

    empty = worker.ast(np.ones(16000, dtype=np.float32), "English", "Spanish", [], priority="final")
    assert empty == ASTResult("", "", False, False)
    assert gemma_calls == []


def test_non_parakeet_language_code_switching_and_errors_fall_back_to_gemma_audio(
    monkeypatch, tmp_path, fake_logmel
):
    audio_calls = []

    def stream_generate(*args, **kwargs):
        prompt = args[2]
        audio_calls.append(kwargs)
        tgt = "English" if "'English: '" in prompt else "Spanish"
        yield SimpleNamespace(
            text=f"Source text\n{tgt}: Translated text",
            token=1,
            generation_tokens=4,
            finish_reason="stop",
        )

    worker = _setup_worker(monkeypatch, tmp_path, [RuntimeError("parakeet boom")], [])
    sys.modules["mlx_vlm"].stream_generate = stream_generate
    monkeypatch.setattr(mlx_worker, "PARAKEET_ASR", "all")

    # Non-Parakeet language skips Parakeet.
    r_ja = worker.ast(np.ones(16000, dtype=np.float32), "Japanese", "English", [], priority="final")
    assert r_ja.complete and worker._parakeet.calls == 0 and "audio" in audio_calls[-1]

    # Code-switching skips Parakeet.
    r_cs = worker.ast(
        np.ones(16000, dtype=np.float32), "English", "Spanish", [],
        code_switching_enabled=True, priority="final",
    )
    assert r_cs.complete and worker._parakeet.calls == 0 and "audio" in audio_calls[-1]

    # Parakeet exception falls back to Gemma audio.
    r_err = worker.ast(np.ones(16000, dtype=np.float32), "English", "Spanish", [], priority="final")
    assert r_err.complete and worker._parakeet.calls == 1 and "audio" in audio_calls[-1]


def test_text_prefix_cache_fault_disables_cache_and_keeps_mtp(monkeypatch, tmp_path, fake_logmel):
    traced = []
    monkeypatch.setattr(mlx_worker, "trace", lambda stage, **f: traced.append(stage))
    worker = _setup_worker(monkeypatch, tmp_path, ["Good morning."], [])
    draft = worker._draft_model = object()
    worker._text_prefix_cache = FakeTextCache(fail=True)
    calls = []

    def stream_generate(*args, **kwargs):
        calls.append(kwargs)
        yield SimpleNamespace(text="Buenos días.", token=5, generation_tokens=2, finish_reason="stop")

    sys.modules["mlx_vlm"].stream_generate = stream_generate
    monkeypatch.setattr(mlx_worker, "PARAKEET_ASR", "all")

    res = worker.ast(np.ones(16000, dtype=np.float32), "English", "Spanish", [], priority="final")
    assert res == ASTResult("Good morning.", "Buenos días.", True, False)
    assert worker._text_prefix_cache is None
    assert worker._draft_model is draft
    assert "text_prefix_cache_failed" in traced and "mtp_fallback" not in traced
    assert calls[-1]["draft_model"] is draft and "input_ids" not in calls[-1]
