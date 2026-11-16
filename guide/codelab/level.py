"""Teaching tank sensor: command a1 reads an ideal uint16 little-endian level."""

from dataclasses import dataclass
from typing import ClassVar

from twinbench_core.models import CustomI2c, I2cTransaction, ReadingType


@dataclass(slots=True, frozen=True)
class LevelSensor(CustomI2c):
    level_mm: int = 750
    reading_types: ClassVar[tuple[tuple[str, ReadingType], ...]] = (("level_mm", int),)

    def __post_init__(self) -> None:
        CustomI2c.__post_init__(self)
        if not 0 <= self.level_mm <= 65535:
            raise ValueError("level_mm must be in 0..65535")

    def transact(self, written: bytes, read_len: int, t_ns: int, state: object) -> I2cTransaction:
        if written != b"\xa1" or read_len != 2:
            return I2cTransaction(None, state, {})
        return I2cTransaction(
            self.level_mm.to_bytes(2, "little"),
            state,
            {"level_mm": self.level_mm},
        )
