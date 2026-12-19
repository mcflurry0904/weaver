import pytest

from weaver.models import CalibrationPoints, Slot
from weaver.vision.geometry import rectangle


@pytest.fixture
def slot():
    return Slot(
        slot_id="phone_01",
        screen_resolution=(1080, 2400),
        safe_margin_mm=2,
        calibration_points=CalibrationPoints(
            pixel=rectangle((1080, 2400)), physical_mm=((20, 20), (92, 20), (92, 180), (20, 180))
        ),
    )
