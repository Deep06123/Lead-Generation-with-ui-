"""Back-compatible shim.

MiniMax used to be the only provider. The implementation moved to src/llm.py
when the pipeline became provider-agnostic; this module keeps the old import
paths working.
"""

from src.llm import MiniMaxClient, parse_json_content, render_prompt

__all__ = ["MiniMaxClient", "parse_json_content", "render_prompt"]
