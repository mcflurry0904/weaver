import asyncio

import pytest

from weaver.config import WeaverConfig, load_config
from weaver.models import SlotSnapshot
from weaver.storage.store import StateStore


async def test_store(tmp_path):
    store = StateStore(tmp_path / "work" / "rack.db")
    await store.open()
    try:
        assert await store.healthy()
        assert await store.rack("a") == (False, "CLOSED")
        assert await store.latest_overlay("s") is None
        await store.save_rack("a", True, "CIRCUIT_OPEN")
        await store.save_slot("a", SlotSnapshot(slot_id="s", charging=True))
        await store.save_slot("a", SlotSnapshot(slot_id="s", temp_c=43))
        await asyncio.gather(
            *(store.log("a", "s", "t", "power.telemetry", temp_c=i) for i in range(10))
        )
        await store.log("a", "s", "u", "snapshot", file="test.png", ts_ms=100)
        assert (await store.traces(1))[0]["trace_id"] == "u"
        assert len(await store.events("t")) == 10
        assert not await store.events("' OR 1=1")
    finally:
        await store.close()
    assert not await store.healthy()
    await store.open()
    try:
        assert await store.latest_overlay("s") == ("u", "test.png")
        assert (await store.slots("a"))["s"].temp_c == 43
        assert not await store.slots("b")
        assert await store.rack("a") == (True, "CIRCUIT_OPEN")
    finally:
        await store.close()


@pytest.mark.parametrize(
    "data",
    [
        {"scheduler": {"min_active": 4}},
        {"power_thermal": {"temp_high_c": 35}},
        {"api": {"port": 0}},
        {"circuit_breaker": {"max_reset_attempts": -1}},
    ],
)
def test_config(data):
    with pytest.raises(ValueError):
        WeaverConfig.model_validate(data)
    assert load_config(preset="virtual").scheduler.policies["phone_02"] == "feed_scroll"
    assert load_config().api.port == 8790
