"""
Amazon Textract as the OCR engine (``OCR_PROVIDER=aws``).

Only the engine call lives here: one image in, its words with boxes and
confidence out. Page images, reading order, low-confidence notes and billing
rules are shared with Google Vision in ``app/processing/ocr.py``.

Credentials come only from the standard AWS chain (role, profile, env), never
from settings. The role needs ``textract:DetectDocumentText``. A Bedrock API
key does not work here. The image is sent inline, so no S3 bucket is used.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from io import BytesIO
from typing import Any, List, Optional, Tuple

#: Textract rejects an image with a side longer than this many pixels.
MAX_IMAGE_SIDE = 10_000
#: Formats sent as they are; anything else is re-encoded first.
_ACCEPTED_FORMATS = {"JPEG", "PNG"}


@dataclass
class TextractRead:
    """One Textract response, in image pixels."""

    text: str = ""  # Textract's own line order
    confidence: Optional[float] = None  # mean word confidence, 0-1
    #: (x0, y0, x1, y1, text, reads left to right)
    words: List[Tuple[float, float, float, float, str, bool]] = field(default_factory=list)


def unavailable_reason() -> Optional[str]:
    """Why Textract cannot be used, or None. Does not check credentials."""
    from app.core.config import settings
    from app.llm.providers.aws import sync_sdk_installed

    if not sync_sdk_installed():
        return "[Error: Amazon Textract needs boto3, which is not installed]"
    if not (settings.aws_region or "").strip():
        return "[Error: Amazon Textract not configured (set AWS_REGION)]"
    return None


def _textract_client() -> Any:
    from app.llm.providers.aws import sync_client
    from app.processing.ocr import REQUEST_TIMEOUT_SECONDS, OcrUnavailable

    reason = unavailable_reason()
    if reason:
        raise OcrUnavailable(reason)
    return sync_client("textract", read_timeout=REQUEST_TIMEOUT_SECONDS)


def _acceptable(image_bytes: bytes) -> Tuple[bytes, int, int]:
    """The image as Textract accepts it, with its size in pixels."""
    from PIL import Image

    from app.processing.ocr import MAX_REQUEST_BYTES, prepare_image

    image = Image.open(BytesIO(image_bytes))
    width, height = image.size
    if (
        image.format in _ACCEPTED_FORMATS
        and max(width, height) <= MAX_IMAGE_SIDE
        and len(image_bytes) <= MAX_REQUEST_BYTES
    ):
        return image_bytes, width, height
    if max(width, height) > MAX_IMAGE_SIDE:
        ratio = MAX_IMAGE_SIDE / max(width, height)
        image = image.convert("RGB").resize(
            (max(1, int(width * ratio)), max(1, int(height * ratio)))
        )
    data = prepare_image(image)
    return data, width, height


def _left_to_right(polygon: Any) -> bool:
    """Whether a word's top edge runs left to right (the page is upright)."""
    if not polygon or len(polygon) < 2:
        return True
    dx = float(polygon[1]["X"]) - float(polygon[0]["X"])
    dy = float(polygon[1]["Y"]) - float(polygon[0]["Y"])
    return dx > 0 and abs(dy) <= dx


def parse_response(response: Any, width: int, height: int) -> TextractRead:
    """Textract's 0-1 page coordinates and 0-100 confidence, in our units."""
    lines: List[str] = []
    words: List[Tuple[float, float, float, float, str, bool]] = []
    scores: List[float] = []
    for block in response.get("Blocks") or []:
        text = (block.get("Text") or "").strip()
        if not text:
            continue
        if block.get("BlockType") == "LINE":
            lines.append(text)
        elif block.get("BlockType") == "WORD":
            if block.get("Confidence") is not None:
                scores.append(float(block["Confidence"]) / 100.0)
            geometry = block.get("Geometry") or {}
            box = geometry.get("BoundingBox")
            if not box:
                continue
            x0, y0 = float(box["Left"]) * width, float(box["Top"]) * height
            words.append((
                x0, y0,
                x0 + float(box["Width"]) * width, y0 + float(box["Height"]) * height,
                text, _left_to_right(geometry.get("Polygon")),
            ))
    return TextractRead(
        text="\n".join(lines),
        confidence=sum(scores) / len(scores) if scores else None,
        words=words,
    )


def read(image_bytes: bytes) -> TextractRead:
    """Read one image. Raises on failure. Records the billed page once."""
    from app.ai.usage import record_ocr_units

    client = _textract_client()
    data, width, height = _acceptable(image_bytes)
    response = client.detect_document_text(Document={"Bytes": data})
    record_ocr_units(1)
    return parse_response(response, width, height)
