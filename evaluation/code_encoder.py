"""Independent, in-memory code-encoder comparison on the exact same indexed chunks."""

from __future__ import annotations

import time
from pathlib import Path

import numpy as np
from numpy.typing import NDArray

from repomind.analysis.chunks import Fragment
from repomind.models import MODELS, verified
from repomind.search.corpus import Corpus, Data

type Matrix = NDArray[np.float32]
type Mask = NDArray[np.int64]


def mean_pool(hidden: Matrix, mask: Mask) -> Matrix:
    """Mean over non-pad token states, then unit length for exact cosine scoring."""
    if hidden.ndim != 3 or mask.shape != hidden.shape[:2] or np.any(mask.sum(axis=1) == 0):
        raise ValueError("Invalid attention mask")
    weighted = hidden * mask[:, :, None].astype(np.float32)
    means = weighted.sum(axis=1) / mask.sum(axis=1, keepdims=True)
    norms = np.linalg.norm(means, axis=1, keepdims=True)
    if np.any(norms <= 1e-10) or not np.isfinite(norms).all():
        raise ValueError("Invalid model output")
    return np.asarray(means / norms, dtype=np.float32)


class CodeEncoder:
    dimension = 768
    batch_size = 4

    def __init__(self, path: Path):
        import onnxruntime as rt
        from tokenizers import Tokenizer

        for filename, digest in MODELS["code"]["files"].items():
            if not verified(path / Path(filename).name, digest):
                raise ValueError("Unverified code encoder")
        rt.disable_telemetry_events()
        options = rt.SessionOptions()
        options.intra_op_num_threads = 4
        options.inter_op_num_threads = 1
        options.add_session_config_entry("session.intra_op.allow_spinning", "0")
        self.tokenizer = Tokenizer.from_file(str(path / "tokenizer.json"))
        self.pad = self.tokenizer.token_to_id("<pad>")
        self.session = rt.InferenceSession(
            str(path / "model_quantized.onnx"),
            sess_options=options,
            providers=["CPUExecutionProvider"],
        )
        self.loaded: dict[str, tuple[list[Fragment], Matrix]] = {}

    def batch(self, rows: list[list[int]]) -> Matrix:
        n = max(map(len, rows))
        if n > 8192:
            raise ValueError("Cannot compare truncated code inputs")
        ids = np.full((len(rows), n), self.pad, dtype=np.int64)
        mask = np.zeros_like(ids)
        for i, row in enumerate(rows):
            ids[i, : len(row)] = row
            mask[i, : len(row)] = 1
        output = self.session.run(
            ["last_hidden_state"], {"input_ids": ids, "attention_mask": mask}
        )[0]
        if output.shape != (len(rows), n, self.dimension):
            raise ValueError("Unexpected code encoder shape")
        return mean_pool(output, mask)

    def index(self, c: Corpus) -> Data:
        t = time.monotonic()
        items = sorted(c.fragments.values(), key=lambda item: item.id)
        rows = [self.tokenizer.encode(item.model_input).ids for item in items]
        order = sorted(range(len(items)), key=lambda i: len(rows[i]))
        matrix = np.zeros((len(items), self.dimension), dtype=np.float32)
        for i in range(0, len(order), self.batch_size):
            indices = order[i : i + self.batch_size]
            matrix[indices] = self.batch([rows[j] for j in indices])
        self.loaded[c.id] = (items, matrix)
        return {
            "repo": c.repo.name,
            "sha": c.snapshot.sha,
            "documents": len(items),
            "tokens": sum(map(len, rows)),
            "max_tokens": max(map(len, rows)),
            "index_ms": round((time.monotonic() - t) * 1000),
        }

    def run(self, c: Corpus, question: str) -> list[Fragment]:
        items, matrix = self.loaded[c.id]
        query = self.batch([self.tokenizer.encode(question).ids])[0]
        order = np.argsort(-(matrix @ query), kind="stable")[:30]
        return [items[int(index)] for index in order]
