"""Group smiles by face, on the server, so a box's slideshow can mix people. Nothing names anyone.

At upload the server finds the largest face in the cleaned JPEG with OpenCV's YuNet detector, turns
it into a 128-number SFace embedding, and gives the smile an anonymous per-box person id ("p1",
"p2", ...): the person whose smiles it is most similar to on average (mean cosine, i.e. average
linkage), if that clears GROUP_COSINE, else a new person. The embedding sits in the box's meta.json
next to the smile, never leaves the server and goes when the smile goes. Nothing per person is
stored: similarity is computed from the embeddings still in the box, so a deleted smile stops
counting at once. regroup() redoes the whole box at once, order-independently (average-linkage
clustering), for boxes grouped under an older rule.

Models: YuNet (face_detection_yunet_2023mar, MIT) and SFace (face_recognition_sface_2021dec,
Apache 2.0) from opencv_zoo, pinned to one commit and to the sha256 of each file (which is also the
file's git-lfs oid). The Modal image downloads them at build time with `python faces.py <dir>`,
which checks the hashes; FaceEmbedder checks them again when the server starts.

Everything except FaceEmbedder and regroup() is plain Python (no numpy, no cv2), so server.py can
group and order smiles without loading OpenCV, and tests can use fake embeddings.
"""

from __future__ import annotations

import base64
import hashlib
import io
import math
import os
import struct
import sys
import threading
import urllib.request
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ZOO_COMMIT = "48b10fa505aeb51fbd127fc60a5c660040e823b7"  # opencv/opencv_zoo main, 2026-10-20


@dataclass(frozen=True)
class Model:
    zoo_path: str  # under models/ in opencv_zoo
    sha256: str  # of the file; also its git-lfs oid in the zoo repo
    size: int

    @property
    def name(self) -> str:
        return self.zoo_path.rsplit("/", 1)[-1]

    @property
    def url(self) -> str:
        return f"https://media.githubusercontent.com/media/opencv/opencv_zoo/{ZOO_COMMIT}/models/{self.zoo_path}"


YUNET = Model(
    "face_detection_yunet/face_detection_yunet_2023mar.onnx",
    "8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4",
    232_589,
)
SFACE = Model(
    "face_recognition_sface/face_recognition_sface_2021dec.onnx",
    "0ba9fbfa01b5270c96627c4ef784da859931e02f04419c829e83484087c34e79",
    38_696_353,
)
MODELS = (YUNET, SFACE)
MODEL_DIR = Path(os.environ.get("SMILEBOX_FACE_MODELS", "~/.cache/smilebox-faces")).expanduser()

# SFace's recommended cosine-similarity threshold for "same person" (opencv_zoo sface.py), tuned
# for verifying one pair of good frontal photos.
SAME_PERSON_COSINE = 0.363
# What grouping uses. 0.363 merged two people in the shared box (2026-12-02): small phone selfies
# (faces ~60 px, upscaled to SFace's 112) of two different men scored 0.30 to 0.39 against each
# other, while the same man scored 0.55 to 0.68 and the other 0.96. 0.45 sits in that gap. Same
# people in public-domain portraits years apart scored 0.71 to 0.78, different people at most 0.24.
GROUP_COSINE = 0.45
DIMS = 128
MIN_SCORE = 0.9  # YuNet's default confidence threshold
MIN_FACE_SIDE = 24  # pixels; smaller boxes are background faces or noise


# ---- embeddings as stored: base64 of 128 little-endian float32s ----


def encode(vec: Iterable[float]) -> str:
    v = list(vec)
    if len(v) != DIMS or not all(math.isfinite(x) for x in v):
        raise ValueError("not a face embedding")
    return base64.b64encode(struct.pack(f"<{DIMS}f", *v)).decode()


def decode(text: str) -> list[float]:
    return list(struct.unpack(f"<{DIMS}f", base64.b64decode(text, validate=True)))


def _unit(v: list[float]) -> list[float]:
    n = math.sqrt(sum(x * x for x in v))
    return [x / n for x in v] if n > 0 else v


def cosine(a: list[float], b: list[float]) -> float:
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(x * x for x in b))
    if na == 0 or nb == 0:
        return -1.0
    return sum(x * y for x, y in zip(a, b, strict=True)) / (na * nb)


# ---- grouping: entries are a box's meta["smiles"] ({smile_id: {"face": b64|None, "person": "pN"}}) ----


def embedding_of(e: Mapping[str, Any]) -> list[float] | None:
    """A stored entry's unit embedding, or None (no face, not looked at, or corrupt)."""
    face = e.get("face")
    if not isinstance(face, str):
        return None
    try:
        return _unit(decode(face))
    except (ValueError, struct.error):  # a corrupt stored value
        return None


def members(entries: Mapping[str, Mapping[str, Any]]) -> dict[str, list[list[float]]]:
    """person -> the unit embeddings of that person's smiles still in the box."""
    out: dict[str, list[list[float]]] = {}
    for e in entries.values():
        person, v = e.get("person"), embedding_of(e)
        if isinstance(person, str) and v is not None:
            out.setdefault(person, []).append(v)
    return out


def assign_person(entries: Mapping[str, Mapping[str, Any]], embedding: list[float]) -> str:
    """The person this embedding belongs to: the one whose smiles it matches best on average, if
    that mean cosine is at least GROUP_COSINE, or a new id one past the highest in use."""
    best, best_sim = None, GROUP_COSINE
    v = _unit(embedding)
    for person, vs in sorted(members(entries).items()):
        sim = sum(sum(x * y for x, y in zip(v, m, strict=True)) for m in vs) / len(vs)
        if sim >= best_sim:
            best, best_sim = person, sim
    if best is not None:
        return best
    used = [int(p[1:]) for p in {e.get("person") for e in entries.values()} if isinstance(p, str) and p[1:].isdigit()]
    return f"p{max(used, default=0) + 1}"


def regroup(ids_oldest_first: list[str], entries: Mapping[str, Mapping[str, Any]]) -> dict[str, str]:
    """smile id -> person for every smile with a readable embedding, from scratch: average-linkage
    clustering (keep merging the two groups with the highest mean pairwise cosine while it is at
    least GROUP_COSINE). The result doesn't depend on upload order. Ids are renumbered p1, p2, ...
    by each person's oldest smile."""
    import numpy as np

    ids = [i for i in ids_oldest_first if embedding_of(entries.get(i, {})) is not None]
    if not ids:
        return {}
    vecs = np.array([embedding_of(entries[i]) for i in ids], dtype=np.float64)
    sums = vecs @ vecs.T  # sums[a, b] = total pairwise cosine between groups a and b
    sizes = np.ones(len(ids))
    alive = np.ones(len(ids), dtype=bool)
    group = list(range(len(ids)))  # smile index -> group index
    while alive.sum() > 1:
        mean = sums / np.outer(sizes, sizes)
        mean[~alive, :] = -np.inf
        mean[:, ~alive] = -np.inf
        np.fill_diagonal(mean, -np.inf)
        a, b = np.unravel_index(int(np.argmax(mean)), mean.shape)
        if mean[a, b] < GROUP_COSINE:
            break
        a, b = min(a, b), max(a, b)
        sums[a, :] += sums[b, :]
        sums[:, a] += sums[:, b]
        sizes[a] += sizes[b]
        alive[b] = False
        group = [a if g == b else g for g in group]
    numbers: dict[int, str] = {}
    out = {}
    for i, g in zip(ids, group, strict=True):  # oldest first, so p1 holds the oldest smile
        out[i] = numbers.setdefault(g, f"p{len(numbers) + 1}")
    return out


NO_FACE = ""  # the group for smiles with no face found, or not looked at yet


def interleave(ids_newest_first: list[str], entries: Mapping[str, Mapping[str, Any]]) -> list[str]:
    """Order smiles so neighbours are different people as far as possible: round-robin across
    person groups, largest group first, newest first within a group. Smiles with no face (or not
    yet looked at) together form one more group. Ties: the group with the newer newest smile first."""
    groups: dict[str, list[str]] = {}
    for sid in ids_newest_first:
        person = entries.get(sid, {}).get("person")
        groups.setdefault(person if isinstance(person, str) else NO_FACE, []).append(sid)
    # Python's sort is stable and the groups were met newest-first, so equal sizes keep that order.
    order = sorted(groups.values(), key=len, reverse=True)
    out: list[str] = []
    for i in range(len(order[0]) if order else 0):
        out.extend(g[i] for g in order if i < len(g))
    return out


# ---- the models (needs opencv-python-headless and numpy) ----


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


class FaceEmbedder:
    """jpeg bytes -> unit-length SFace embedding of the largest face, or None when there is no face.
    Raises on anything unexpected (the caller then leaves the smile ungrouped)."""

    def __init__(self, model_dir: Path = MODEL_DIR) -> None:
        for m in MODELS:
            if sha256_of(model_dir / m.name) != m.sha256:
                raise ValueError(f"{m.name} isn't the pinned model file (sha256 mismatch)")
        import cv2

        self.cv2 = cv2
        cv2.setNumThreads(2)  # don't take every core from the threads serving the slideshow
        self.detector = cv2.FaceDetectorYN.create(str(model_dir / YUNET.name), "", (320, 320), MIN_SCORE)
        self.recognizer = cv2.FaceRecognizerSF.create(str(model_dir / SFACE.name), "")
        self.lock = threading.Lock()  # cv2 nets aren't safe to call from two threads at once

    def __call__(self, jpeg: bytes) -> list[float] | None:
        import numpy as np
        from PIL import Image

        with Image.open(io.BytesIO(jpeg)) as img:
            rgb = np.asarray(img.convert("RGB"))
        bgr = np.ascontiguousarray(rgb[:, :, ::-1])
        h, w = bgr.shape[:2]
        with self.lock:
            self.detector.setInputSize((w, h))
            _, found = self.detector.detect(bgr)
            if found is None:
                return None
            big = [f for f in found if min(f[2], f[3]) >= MIN_FACE_SIDE]
            if not big:
                return None
            face = max(big, key=lambda f: f[2] * f[3])
            aligned = self.recognizer.alignCrop(bgr, face)
            feature = self.recognizer.feature(aligned)
        vec = [float(x) for x in np.asarray(feature, dtype=np.float32).reshape(-1)]
        if len(vec) != DIMS:
            raise ValueError(f"SFace gave {len(vec)} numbers, not {DIMS}")
        return _unit(vec)


def load_faces(model_dir: Path = MODEL_DIR) -> FaceEmbedder | None:
    """The embedder, or None if a model file is missing or not the pinned one: smiles then stay
    ungrouped (the slideshow is newest first) until a backfill after the models are back."""
    try:
        return FaceEmbedder(model_dir)
    except Exception as e:  # missing, altered, no cv2: grouping off, never a dead server
        print(f"smilebox: face grouping off: {e}")
        return None


def fetch(model_dir: Path) -> None:
    """Download the pinned model files into model_dir, refusing any whose sha256 is wrong."""
    model_dir.mkdir(parents=True, exist_ok=True)
    for m in MODELS:
        dest = model_dir / m.name
        if dest.exists() and sha256_of(dest) == m.sha256:
            continue
        tmp = dest.with_suffix(".part")
        with urllib.request.urlopen(m.url, timeout=120) as r, tmp.open("wb") as f:  # noqa: S310 (fixed https URL)
            while chunk := r.read(1 << 20):
                f.write(chunk)
        got = sha256_of(tmp)
        if got != m.sha256:
            tmp.unlink()
            raise SystemExit(f"{m.name}: sha256 {got}, expected {m.sha256}")
        tmp.replace(dest)
        print(f"{m.name}: ok")


if __name__ == "__main__":
    fetch(Path(sys.argv[1]) if len(sys.argv) > 1 else MODEL_DIR)
