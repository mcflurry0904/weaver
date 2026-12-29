"""只保留接口，不提供任何破坏行为。"""

from typing import Protocol


class EmergencyPurgeHook(Protocol):
    armed: bool

    async def invoke(self, rack_id: str) -> None: ...


class UnarmedPurgeHook:
    armed = False

    async def invoke(self, rack_id: str) -> None:
        raise NotImplementedError("预留接口，未装配，未执行任何操作")
