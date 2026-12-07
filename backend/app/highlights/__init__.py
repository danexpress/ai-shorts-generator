from ..llm import ClaudeModel, InvalidOutput, LLMUnavailable
from ..llm_openai import build_llm
from .prompt import PROMPT_VERSION
from .service import HighlightFailed, NoHighlights, find_highlights


def build_model(settings):
    """Claude, or OpenAI when HIGHLIGHT_MODEL starts with `openai:`."""
    return build_llm(
        settings,
        settings.highlight_model,
        settings.highlight_effort,
        settings.highlight_fallbacks,
        purpose="Highlight",
        max_tokens=16000,
    )


__all__ = [
    "PROMPT_VERSION",
    "ClaudeModel",
    "HighlightFailed",
    "InvalidOutput",
    "LLMUnavailable",
    "NoHighlights",
    "build_model",
    "find_highlights",
]
