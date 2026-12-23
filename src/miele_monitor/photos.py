"""Free, local photo reading: text on the machine (OCR) and comparison with known photos.

Optional: pip install '.[photos]'. Nothing is sent to an online service.

1. OCR reads the brand, the series, a model code or a rating plate ("FD 9805") when visible. That text goes
   through the same rules as the listing text.
2. The comparison turns a photo into a vector and looks for the most similar photos of the same brand and type
   among listings whose build year is known. The base fills itself from those listings. Only vectors and years
   are stored, never the photos. The result is a range taken from look-alikes: the weakest evidence.

`python -m miele_monitor.photos` measures how often the comparison is right on the current base.
"""

from __future__ import annotations

import io
import logging
import math
import re
import struct
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Protocol

from miele_monitor.config import PhotoConfig
from miele_monitor.store import Store

log = logging.getLogger(__name__)

MAX_IMAGE_BYTES = 8_000_000
MAX_PIXELS = 40_000_000
MODEL_NAME = "Qdrant/clip-ViT-B-32-vision"
TOP_K = 5


class PhotoError(ValueError):
    pass


@dataclass(frozen=True)
class TextBox:
    """One piece of text on an image; coordinates are fractions of the image width and height."""

    text: str
    x: float
    top: float
    bottom: float


class Engine(Protocol):
    def boxes(self, image: bytes) -> list[TextBox]: ...

    def text(self, image: bytes) -> str: ...

    def vector(self, image: bytes) -> list[float] | None: ...


def _open(image: bytes) -> Any:
    from PIL import Image

    if len(image) > MAX_IMAGE_BYTES:
        raise PhotoError("image too large")
    try:
        im = Image.open(io.BytesIO(image))
        if im.format not in ("JPEG", "PNG", "WEBP"):
            raise PhotoError(f"unsupported image format {im.format}")
        if im.width * im.height > MAX_PIXELS:
            raise PhotoError("too many pixels")
        return im.convert("RGB")
    except PhotoError:
        raise
    except Exception as e:  # noqa: BLE001 - Pillow raises many types on broken files
        raise PhotoError("not a readable image") from e


class LocalEngine:
    """RapidOCR and a CLIP image model, both running on the CPU. Loaded on first use."""

    def __init__(self) -> None:
        from rapidocr_onnxruntime import RapidOCR  # fails here when '.[photos]' is not installed

        self._ocr = RapidOCR()
        self._clip: Any = None
        self._clip_failed = False

    def text(self, image: bytes) -> str:
        import numpy as np

        im = _open(image)
        if max(im.size) < 1400:  # panel text is tiny on listing thumbnails
            f = min(2.0, 1400 / max(im.size))
            im = im.resize((round(im.width * f), round(im.height * f)))
        result, _ = self._ocr(np.asarray(im)[:, :, ::-1])
        return " ".join(str(r[1]) for r in result or [] if float(r[2]) >= 0.6)

    def boxes(self, image: bytes) -> list[TextBox]:
        """Text with positions, for screenshots. Telegram shrinks photos to 1280 px, so they are enlarged first."""
        import numpy as np

        im = _open(image)
        f = min(2.0, 1200 / min(im.size))
        if f > 1:
            im = im.resize((round(im.width * f), round(im.height * f)))
        result, _ = self._ocr(np.asarray(im)[:, :, ::-1])
        out = []
        for quad, text, score in result or []:
            if float(score) >= 0.5:
                ys = [p[1] / im.height for p in quad]
                out.append(TextBox(str(text).strip(), min(p[0] for p in quad) / im.width, min(ys), max(ys)))
        return sorted(out, key=lambda b: (b.top, b.x))

    def vector(self, image: bytes) -> list[float] | None:
        if self._clip_failed:
            return None
        im = _open(image)
        try:
            if self._clip is None:
                from fastembed import ImageEmbedding

                self._clip = ImageEmbedding(MODEL_NAME)  # downloaded once, then local
            return [float(v) for v in next(iter(self._clip.embed([im])))]
        except Exception as e:  # noqa: BLE001 - no model: keep the OCR part working
            log.warning("photo comparison unavailable: %s", e)
            self._clip_failed = True
            return None


def load_engine(cfg: PhotoConfig) -> Engine | None:
    if not cfg.enabled:
        return None
    try:
        return LocalEngine()
    except ImportError:
        log.warning("photos.enabled is true but the packages are missing: pip install '.[photos]'")
        return None


def clean_ocr(text: str) -> str:
    """'Serie2', 'Serie|6' and 'Serrel 6' style readings become 'Serie 6'."""
    t = re.sub(r"\bSer+[il1]e?[|l\s]*([2468])\b", r"Serie \1", text, flags=re.I)
    # A year read with letters: "202l" or "2O21".
    t = re.sub(r"\b2[0Oo][0-2Oo][0-9lI|Oo](?![0-9A-Za-z])",
               lambda m: m[0].translate(str.maketrans("OolI|", "00111")), t)
    return re.sub(r"\s+", " ", t).strip()[:1000]


def pack(v: list[float]) -> bytes:
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return struct.pack(f"<{len(v)}f", *(x / n for x in v))


def similarity(a: bytes, b: bytes) -> float:
    if len(a) != len(b):
        return 0.0  # vectors of another model
    n = len(a) // 4
    return sum(x * y for x, y in zip(struct.unpack(f"<{n}f", a), struct.unpack(f"<{n}f", b)))


def match_years(vec: bytes, refs: list[Any], cfg: PhotoConfig) -> tuple[int, int] | None:
    """Year range of the closest photos, or None when too few are close enough."""
    scored = sorted(((similarity(vec, r["vector"]), r) for r in refs), key=lambda t: -t[0])[:TOP_K]
    close = [r for s, r in scored if s >= cfg.min_similarity]
    if len(close) < cfg.min_neighbours:
        return None
    return min(r["year_min"] for r in close), max(r["year_max"] for r in close)


@dataclass
class PhotoResult:
    text: str
    years: tuple[int, int] | None


class PhotoReader:
    def __init__(self, engine: Engine, store: Store, cfg: PhotoConfig) -> None:
        self.engine, self.store, self.cfg = engine, store, cfg

    def read_text(self, image: bytes) -> str:
        return clean_ocr(self.engine.text(image))

    def compare(self, image: bytes, brand: str, typ: str) -> tuple[int, int] | None:
        refs = self.store.photo_refs(brand, typ)
        if len(refs) < self.cfg.min_neighbours:
            return None
        v = self.engine.vector(image)
        return match_years(pack(v), refs, self.cfg) if v else None

    def learn(self, image: bytes, key: tuple[str, str], brand: str, typ: str, years: tuple[int, int],
              now: datetime) -> bool:
        v = self.engine.vector(image)
        if not v:
            return False
        self.store.add_photo_ref(*key, brand, typ, *years, pack(v), now)
        return True


def evaluate_base(store: Store, cfg: PhotoConfig, out: Callable[[str], None] = print) -> tuple[int, int, int]:
    """Leave-one-out check: (photos, answers given, answers whose range contains the real year)."""
    refs = store.photo_refs()
    answered = right = 0
    for r in refs:
        others = [o for o in refs if o["listing_id"] != r["listing_id"] and o["brand"] == r["brand"]
                  and o["type"] == r["type"]]
        got = match_years(r["vector"], others, cfg)
        if got:
            answered += 1
            right += got[0] <= r["year_max"] and got[1] >= r["year_min"]
    out(f"{len(refs)} photos in the base, {answered} answered, {right} right")
    return len(refs), answered, right


if __name__ == "__main__":
    from miele_monitor.config import load_config

    _cfg = load_config()
    evaluate_base(Store(_cfg.data_dir / "monitor.db"), _cfg.photos)
