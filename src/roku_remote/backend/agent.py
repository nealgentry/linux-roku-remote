"""Replaceable local classifier for educational vs non-educational content.

The default model is a tiny bag-of-words scorer that runs on a small Linux
computer with no extra packages. Swap it by passing another ContentClassifier
into RemoteBackend, or by setting ROKU_REMOTE_CLASSIFIER to
`package.module:ClassName`.
"""

from __future__ import annotations

import importlib
import json
import math
import os
import re
from pathlib import Path
from typing import Protocol

from roku_remote.backend.models import Classification, NowPlaying

TOKEN = re.compile(r"[a-z0-9]+")
DEFAULT_MODEL_PATH = Path(__file__).with_name("educational_model.json")


class ContentClassifier(Protocol):
    model_id: str

    def classify(self, playing: NowPlaying) -> Classification:
        ...


class LocalBagOfWordsClassifier:
    """Lightweight local model loaded from a JSON weights file."""

    def __init__(self, model_path: Path | None = None) -> None:
        path = Path(model_path) if model_path else Path(
            os.environ.get("ROKU_REMOTE_MODEL", DEFAULT_MODEL_PATH)
        )
        payload = json.loads(path.read_text(encoding="utf-8"))
        self.model_id = str(payload.get("id") or path.name)
        self.bias = float(payload.get("bias") or 0.0)
        self.threshold = float(payload.get("threshold") or 0.0)
        self.weights = {str(key).lower(): float(value) for key, value in (payload.get("weights") or {}).items()}

    def classify(self, playing: NowPlaying) -> Classification:
        if not playing.title_known or not playing.title:
            return Classification(
                label="unknown",
                confidence=0.0,
                reason="No program title or description was available to classify.",
                model_id=self.model_id,
            )
        text = " ".join(
            part
            for part in (playing.title, playing.description, playing.channel_name, playing.rating)
            if part
        )
        score = self.score_text(text)
        if score >= self.threshold:
            label = "educational"
            reason = f"Local model scored the known title and description as educational ({score:.2f})."
        else:
            label = "non_educational"
            reason = f"Local model scored the known title and description as not educational ({score:.2f})."
        confidence = 1.0 / (1.0 + math.exp(-abs(score)))
        return Classification(label=label, confidence=confidence, reason=reason, model_id=self.model_id)

    def score_text(self, text: str) -> float:
        tokens = TOKEN.findall(text.lower())
        if not tokens:
            return self.bias
        total = self.bias
        hits = 0
        for token in tokens:
            if token in self.weights:
                total += self.weights[token]
                hits += 1
        if hits == 0:
            # Known title, but no model features. Stay slightly negative so
            # child mode does not treat unfamiliar titles as educational.
            return min(self.bias, -0.05)
        return total


def load_classifier() -> ContentClassifier:
    spec = os.environ.get("ROKU_REMOTE_CLASSIFIER", "").strip()
    if not spec:
        return LocalBagOfWordsClassifier()
    if ":" not in spec:
        raise ValueError("ROKU_REMOTE_CLASSIFIER must look like package.module:ClassName")
    module_name, class_name = spec.split(":", 1)
    module = importlib.import_module(module_name)
    factory = getattr(module, class_name)
    classifier = factory()
    if not hasattr(classifier, "classify"):
        raise TypeError("Custom classifier must provide classify()")
    return classifier
