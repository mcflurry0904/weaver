from typing import Protocol

from ..models import ActionIntent, ScreenObservation


class VLMProvider(Protocol):
    async def suggest(self, observation: ScreenObservation) -> ActionIntent | None: ...


class NullProvider:
    async def suggest(self, observation: ScreenObservation) -> None:
        return None
