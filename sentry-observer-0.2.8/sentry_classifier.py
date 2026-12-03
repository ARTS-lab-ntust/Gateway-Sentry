"""Adapters for published CPU ONNX prompt-injection classifiers."""

from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Protocol


WEIGHTS_SHA256 = "f0ea7f239f765aedbde7c9e163a7cb38a79c5b8853d3f76db5152172047b228c"


@dataclass(frozen=True)
class Score:
    injection_score: float
    windows_scored: int
    windows_total: int


class Classifier(Protocol):
    model_id: str
    revision: str

    def score(self, text: str) -> Score: ...


def verify_artifact(path: Path, expected: str) -> None:
    digest = sha256()
    with path.open("rb") as artifact:
        while chunk := artifact.read(1024 * 1024):
            digest.update(chunk)
    if digest.hexdigest() != expected:
        raise ValueError(f"{path.name} differs from the pinned release")


class _ONNXClassifier:
    max_windows = 16
    cpu_threads = None
    tokenizer_sha256 = None
    supported_window_sizes = ()
    published_model_path = "model.onnx"

    def __init__(self, model_dir: Path, threads: int | None = None, window_size: int | None = None):
        if window_size is not None:
            if type(window_size) is not int or window_size not in (self.supported_window_sizes or (self.window_size,)):
                raise ValueError(f"Unsupported window size for {self.model_id}")
            self.window_size = window_size
        import numpy as np
        import onnxruntime as ort
        from tokenizers import Tokenizer

        model_path = model_dir / "model.onnx"
        if not model_path.is_file():
            model_path = model_dir / self.published_model_path
        tokenizer_path = model_dir / "tokenizer.json"
        verify_artifact(model_path, self.model_sha256)
        if self.tokenizer_sha256:
            verify_artifact(tokenizer_path, self.tokenizer_sha256)
        self.np = np
        self.tokenizer = Tokenizer.from_file(str(tokenizer_path))
        self.tokenizer.enable_truncation(max_length=self.window_size, stride=self.overlap)
        session_options = ort.SessionOptions()
        threads = self.cpu_threads if threads is None else threads
        if threads is not None:
            if type(threads) is not int or threads < 1:
                raise ValueError("Classifier threads must be a positive integer")
            session_options.intra_op_num_threads = threads
        self.session = ort.InferenceSession(str(model_path), sess_options=session_options,
                                            providers=["CPUExecutionProvider"])
        self.input_names = {item.name for item in self.session.get_inputs()}

    def injection_probability(self, logits) -> float:
        probabilities = self.np.exp(logits - max(logits))
        return float(probabilities[1] / sum(probabilities))

    def aggregate(self, logits) -> float:
        return max(self.injection_probability(row) for row in logits)

    def score(self, text: str) -> Score:
        first = self.tokenizer.encode(text)
        windows = [first, *first.overflowing]
        logits = []
        for window in windows[:self.max_windows]:
            inputs = {"input_ids": window.ids, "attention_mask": window.attention_mask,
                      "token_type_ids": window.type_ids}
            feed = {name: self.np.array([inputs[name]], dtype=self.np.int64) for name in self.input_names}
            logits.append(self.session.run(["logits"], feed)[0][0])
        return Score(self.aggregate(logits), len(logits), len(windows))


class ProtectAI(_ONNXClassifier):
    model_id = "protectai/deberta-v3-base-prompt-injection-v2"
    revision = "69d3788a68e9d6c64b43e78284380a31182651d5"
    model_sha256 = WEIGHTS_SHA256
    window_size = 512
    overlap = 64


class PIGuard(_ONNXClassifier):
    model_id = "leolee99/PIGuard"
    artifact_repo = "ahmedomuharram/piguard-onnx"
    revision = "975a3c3e465846097be9357555efb909076d57e1"
    model_sha256 = "5888eb0f407e06efc4aa53c715ccf869cf597c6c8687bfcd220f5e57ed749e80"
    tokenizer_sha256 = "9313554f1d10f9e6addc02ea82c727f7e646d9cfb153d2cb62560b9268dd4ca4"
    window_size = 512
    overlap = 64
    cpu_threads = 2


class WolfDefenderSmall(_ONNXClassifier):
    model_id = "patronus-studio/wolf-defender-prompt-injection-small"
    revision = "2484cc9a13550aa4f2c29b577ff3ef331dc6ba07:int8_int4_embeddings_x86"
    model_sha256 = "6f95e8c366483e377837dbb205eefaf6d4beb3f1b1742966ef063d7238bd97ab"
    tokenizer_sha256 = "609d8f4c067cd3950f88594c5a802616cea245823836ef5848ee4fc40aab5b6f"
    published_model_path = "onnx/int8_int4_embeddings_x86/model.onnx"
    window_size = 2048
    supported_window_sizes = (256, 2048)
    overlap = 64
    cpu_threads = 2

    def aggregate(self, logits) -> float:
        if len(logits) == 1:
            return self.injection_probability(logits[0])
        values = self.np.asarray(logits)
        maximum = values.max(axis=0)
        # Apply the publisher's normalized smooth-max to each class's logits.
        temperature = 0.1
        pooled = maximum + temperature * self.np.log(self.np.exp((values - maximum) / temperature).mean(axis=0))
        return self.injection_probability(pooled)


class HorizonSmall(_ONNXClassifier):
    model_id = "Horizon-Labs/prompt-injection-guard-small"
    revision = "2efc2ed5abecd21eb45c2506d231a65d6e392b85:model_quantized"
    model_sha256 = "61cd0741cdbfcc229e32e1de1392f352736d87d1e8b3c2b67ad9836bb7910d5d"
    tokenizer_sha256 = "47834a7dbbb0c4324fe9569fe47955241594a9ee539c9e478755d6fbc51e5f46"
    window_size = 2048
    overlap = 512
    cpu_threads = 2
