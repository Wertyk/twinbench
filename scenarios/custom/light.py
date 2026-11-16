"""Small BH1750-compatible teaching sensor; immediate ideal measurements."""

from dataclasses import dataclass
from math import ceil
from typing import ClassVar

from twinbench_core.models import CustomI2c, I2cTransaction, ReadingType


@dataclass(slots=True, frozen=True)
class LightSensor(CustomI2c):
    illuminance_lux: float = 100.0
    initial_state: ClassVar[object] = False
    reading_types: ClassVar[tuple[tuple[str, ReadingType], ...]] = (("illuminance_lux", float),)

    def transact(self, written: bytes, read_len: int, t_ns: int, state: object) -> I2cTransaction:
        if written == b"\x01" and read_len == 0:
            return I2cTransaction(b"", False, {})
        if written == b"\x10" and read_len == 0:
            return I2cTransaction(b"", True, {})
        if not written and read_len == 2 and state is True:
            raw = max(0, min(65535, ceil(self.illuminance_lux * 1.2)))
            return I2cTransaction(raw.to_bytes(2, "big"), state, {"illuminance_lux": raw / 1.2})
        return I2cTransaction(None, state, {})
