"""
The AI_STACK switch: one word selects the whole AI side of the service.

``AI_STACK=google`` or ``AI_STACK=aws`` loads ``app/ai_stacks/<name>.env``
over every other setting (see ``Settings.settings_customise_sources``). This
module keeps the two apart: under one stack, nothing of the other may be
configured, and ``ModelRouter`` refuses it again on every call.

Unset, nothing here applies and the individual settings work as before.
"""

from __future__ import annotations

from typing import List, Optional

from app.core.config import settings
from app.llm.config import Profile, model_family

_AWS_PROVIDERS = ("bedrock", "sagemaker")


def current_stack() -> Optional[str]:
    return getattr(settings, "ai_stack", None) or None


def google_allowed() -> bool:
    """False only under AI_STACK=aws, where no Google AI service may be used."""
    return current_stack() != "aws"


def blocked_by_stack(profile: Profile) -> Optional[str]:
    """Why ``profile`` may not be used under the selected stack, or None.

    A gate0 profile is judged by its model's family: gate0 serves both sides.
    """
    stack = current_stack()
    gemini = profile.provider == "gemini" or model_family(profile.model) == "gemini"
    if stack == "aws" and gemini:
        return "AI_STACK=aws: Gemini is switched off"
    if stack == "google" and (profile.provider in _AWS_PROVIDERS or not gemini):
        return "AI_STACK=google: only Gemini models are allowed"
    return None


def service_problems() -> List[str]:
    """OCR, speech and storage settings that belong to the other stack."""
    stack = current_stack()
    if stack is None:
        return []
    return [
        f"AI_STACK={stack} but {name.upper()}={getattr(settings, name)}"
        for name in ("ocr_provider", "speech_provider", "storage_provider")
        if getattr(settings, name) != stack
    ]
