"""Cross-platform native Gemini Desktop executor (macOS AX / Windows UIA)."""

from .executor import GeminiDesktopExecutor
from .helper import NativeHelperClient, resolve_compiler

__all__ = ["GeminiDesktopExecutor", "NativeHelperClient", "resolve_compiler"]
