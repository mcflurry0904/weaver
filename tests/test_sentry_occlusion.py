import numpy as np

from weaver.config import WeaverConfig
from weaver.models import CameraFrame
from weaver.vision.sentry import SentryWatcher


def test_beam_and_cadence(slot):
    watcher = SentryWatcher(WeaverConfig())

    def diff(t, y, value):
        image = np.zeros((400, 400, 3), np.uint8)
        image[20:181, 20:93] = value
        image[max(y - 15, 0) : y + 15] = 80
        return watcher.update(CameraFrame(image, t, t, (320, y), False), [slot], np.eye(3))

    assert diff(0, 300, 255) == {}
    assert diff(100, 320, 0) == {}
    assert diff(500, 100, 0) == {}
    assert diff(1000, 195, 0) == {}
    assert diff(1500, 230, 255) == {}
    assert diff(2000, 270, 80)["phone_01"] > 170


async def test_beam_projection_and_watch(slot):
    watcher = SentryWatcher(WeaverConfig(beam_projection=(1, -55)))
    im = np.zeros((400, 400, 3), np.uint8)
    assert watcher.occluded(CameraFrame(im, 1, 1, (200, 225), False), slot)
    watcher.update(CameraFrame(im, 2, 2, (200, 300), False), [slot], np.eye(3))

    class Cameras:
        async def wait(self, *args):
            return CameraFrame(im + 50, 3, 502, (200, 300), False)

    stream = watcher.watch(Cameras(), None, [slot], np.eye(3), "t")
    assert (await anext(stream))[slot.slot_id] == 50
    await stream.aclose()
