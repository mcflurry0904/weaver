import asyncio
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

from ..clients.camera import now_ms
from .models import Cloth, ProviderRegistration


@dataclass
class Lease:
    provider: ProviderRegistration
    expires_at_ms: int
    online: bool = True


class ProviderRegistry:
    """租约在进程内维护。重启或超时后，服务用同一份目录重新注册。"""

    def __init__(self, emit: Callable[[str, str | None, dict[str, Any]], None]):
        self._leases: dict[str, Lease] = {}
        self._emit = emit

    def _notify(self, key: str, online: bool) -> None:
        self._emit("cloth.catalog.updated", None, dict(provider_id=key, online=online))

    def register(self, provider: ProviderRegistration) -> int:
        expiry = now_ms() + provider.ttl_sec * 1000
        self._leases[provider.provider_id] = Lease(provider, expiry)
        self._notify(provider.provider_id, True)
        return expiry

    def heartbeat(self, key: str) -> int | None:
        self.expire()
        lease = self._leases.get(key)
        if not lease or not lease.online:
            return None
        lease.expires_at_ms = now_ms() + lease.provider.ttl_sec * 1000
        return lease.expires_at_ms

    def remove(self, key: str) -> bool:
        if self._leases.pop(key, None) is None:
            return False
        self._notify(key, False)
        return True

    def expire(self) -> None:
        now = now_ms()
        for key, lease in tuple(self._leases.items()):
            if now >= lease.expires_at_ms + 60_000:
                self.remove(key)
            elif lease.online and now >= lease.expires_at_ms:
                lease.online = False
                self._notify(key, False)

    async def monitor(self) -> None:
        while True:
            await asyncio.sleep(1)
            self.expire()

    def get(self, key: str) -> ProviderRegistration | None:
        self.expire()
        lease = self._leases.get(key)
        return lease.provider if lease and lease.online else None

    def providers(self) -> list[dict[str, Any]]:
        self.expire()
        return [
            item.provider.model_dump() | dict(online=item.online, expires_at_ms=item.expires_at_ms)
            for item in self._leases.values()
        ]

    def available(
        self, provider_id: str | None = None, cartridge: str | None = None
    ) -> Iterator[tuple[ProviderRegistration, Cloth]]:
        self.expire()
        for key, lease in self._leases.items():
            if not lease.online or (provider_id and provider_id != key):
                continue
            for cloth in lease.provider.cloths:
                if not cartridge or cartridge == cloth.cloth_id:
                    yield lease.provider, cloth

    def catalog(self) -> list[dict[str, Any]]:
        return [
            cloth.model_dump()
            | dict(
                provider_id=provider.provider_id,
                provider_name=provider.name,
                online=True,
                slot_bindings=provider.slot_bindings,
            )
            for provider, cloth in self.available()
        ]
