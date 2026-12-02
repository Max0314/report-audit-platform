from typing import Protocol


class SemanticClient(Protocol):
    def review(self, system_prompt: str, context: dict, timeout_seconds: float | None = None) -> dict:
        ...
