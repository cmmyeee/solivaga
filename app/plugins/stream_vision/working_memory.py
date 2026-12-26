from __future__ import annotations

from collections import deque
from typing import Any


class VisualWorkingMemory:
    """Three capacity-limited working memory layers (sink / ring / text) matching dsh-streamvision."""

    def __init__(self, max_sink: int = 8, max_ring: int = 16, max_text: int = 24) -> None:
        self.sink: deque[dict[str, Any]] = deque(maxlen=max_sink)
        self.ring: deque[dict[str, Any]] = deque(maxlen=max_ring)
        self.text: deque[dict[str, Any]] = deque(maxlen=max_text)

    def _layer(self, name: str) -> deque[dict[str, Any]]:
        if name == "sink":
            return self.sink
        if name == "ring":
            return self.ring
        if name == "text":
            return self.text
        raise ValueError(f"无效的视觉记忆层: {name}")

    def append(self, layer: str, item: dict[str, Any]) -> None:
        self._layer(layer).append(item)

    def read(self, layer: str | None = None) -> dict[str, list[dict[str, Any]]]:
        if layer:
            return {layer: list(self._layer(layer))}
        return {
            "sink": list(self.sink),
            "ring": list(self.ring),
            "text": list(self.text),
        }

    def clear(self, layer: str | None = None) -> None:
        if layer:
            self._layer(layer).clear()
        else:
            self.sink.clear()
            self.ring.clear()
            self.text.clear()
