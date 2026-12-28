from __future__ import annotations

import hashlib
import math
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Protocol

import numpy as np
from numpy.typing import NDArray

from repomind.config import EMBED_DIM, QWEN_REVISION, Settings
from repomind.models import MODELS, verified
from repomind.search.lexicon import lexemes, query_terms, tokens

type Vector = NDArray[np.float32]
TASK = "Retrieve Python code and documentation supporting an answer to a developer question."


class Encoder(Protocol):
    def count(self, text: str) -> int: ...
    def encode(self, texts: Sequence[str], *, query: bool = False) -> list[Vector]: ...


class Reranker(Protocol):
    def scores(self, query: str, documents: Sequence[str]) -> list[float]: ...


def normalise(vector: Vector) -> Vector:
    norm = float(np.linalg.norm(vector))
    if vector.shape != (EMBED_DIM,) or not math.isfinite(norm) or norm <= 1e-10:
        raise ValueError("Invalid embedding")
    return np.asarray(vector / norm, dtype=np.float32)


class FeatureEncoder:
    """Offline baseline. Signed feature hashing, not a learned semantic model."""

    def count(self, text: str) -> int:
        return tokens(text)

    def encode(self, texts: Sequence[str], *, query: bool = False) -> list[Vector]:
        vectors: list[Vector] = []
        for text in texts:
            vector = np.zeros(EMBED_DIM, dtype=np.float32)
            terms = query_terms(text) if query else list(lexemes(text))
            frequencies = Counter(terms or [text[:64]])
            for term, freq in frequencies.items():
                weight = 1 + math.log(freq)
                key = int.from_bytes(hashlib.blake2s(term.encode(), digest_size=4).digest())
                vector[key % EMBED_DIM] += (-1 if key >> 31 else 1) * weight
            if not np.any(vector):
                vector[0] = 1
            vectors.append(normalise(vector))
        return vectors


class _Qwen:
    def __init__(self, path: Path, role: str):
        import onnxruntime as rt
        from tokenizers import Tokenizer

        rt.disable_telemetry_events()
        files = MODELS[role]["files"]
        for filename, digest in files.items():
            if not verified(path / Path(filename).name, digest):
                raise ValueError(f"Unverified {role} files")
        options = rt.SessionOptions()
        options.intra_op_num_threads = 4
        options.inter_op_num_threads = 1
        options.add_session_config_entry("session.intra_op.allow_spinning", "0")
        self.tokenizer = Tokenizer.from_file(str(path / "tokenizer.json"))
        self.session = rt.InferenceSession(
            str(path / "model_quantized.onnx"),
            sess_options=options,
            providers=["CPUExecutionProvider"],
        )
        self.cache_names = [
            item.name
            for item in self.session.get_inputs()
            if item.name.startswith("past_key_values.")
        ]

    def _infer(self, padded: list[list[int]], output: str) -> Vector:
        batch = len(padded)
        length = max(map(len, padded))
        ids = np.full((batch, length), 151643, dtype=np.int64)
        mask = np.zeros_like(ids)
        for i, row in enumerate(padded):
            ids[i, -len(row) :] = row
            mask[i, -len(row) :] = 1
        inputs = {
            "input_ids": ids,
            "attention_mask": mask,
            "position_ids": (np.cumsum(mask, axis=1) - 1).clip(min=0),
            **{name: np.zeros((batch, 8, 0, 128), dtype=np.float32) for name in self.cache_names},
        }
        # The last real token is at index -1 because padding is on the left.
        return np.array(self.session.run([output], inputs)[0][:, -1, :], dtype=np.float32)


class QwenEncoder(_Qwen):
    def __init__(self, path: Path):
        super().__init__(path, "encoder")

    def count(self, text: str) -> int:
        return len(self.tokenizer.encode(text).ids)

    def encode(self, texts: Sequence[str], *, query: bool = False) -> list[Vector]:
        inputs = [f"Instruct: {TASK}\nQuery: {text}" if query else text for text in texts]
        rows = [self.tokenizer.encode(text).ids for text in inputs]
        if not rows:
            return []
        if not query and any(len(row) > 800 for row in rows):
            raise ValueError("Chunk exceeds model limit")
        if query:
            rows = [[*row[:799], row[-1]] if len(row) > 800 else row for row in rows]
        return [normalise(vec) for vec in self._infer(rows, "last_hidden_state")]


class QwenReranker(_Qwen):
    def __init__(self, path: Path):
        super().__init__(path, "reranker")

    def scores(self, query: str, documents: Sequence[str]) -> list[float]:
        if len(documents) > 20:
            raise ValueError("Too many rerank candidates")
        prefix = (
            "<|im_start|>system\nDecide if the document answers the query under the given instruction. "
            "Reply only yes or no.<|im_end|>\n<|im_start|>user\n"
            f"<Instruct>: {TASK}\n<Query>: {query}\n<Document>: "
        )
        suffix = "<|im_end|>\n<|im_start|>assistant\n<think>\n\n</think>\n\n"
        tail = self.tokenizer.encode(suffix, add_special_tokens=False).ids
        yes, no = (self.tokenizer.token_to_id(word) for word in ("yes", "no"))
        result = []
        for doc in documents:
            row = self.tokenizer.encode(prefix + doc, add_special_tokens=False).ids[:768] + tail
            logits = self._infer([row], "logits")[0]
            delta = float(logits[no] - logits[yes])
            result.append(1 / (1 + math.exp(max(-80, min(80, delta)))))
        return result


def make_encoder(settings: Settings) -> Encoder:
    if settings.encoder == "features":
        return FeatureEncoder()
    if settings.encoder_revision != QWEN_REVISION:
        raise ValueError("Encoder revision does not match model lock")
    return QwenEncoder(settings.encoder_dir)
