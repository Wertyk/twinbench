"""The overflow evidence rejects sequence gaps and frames at/after the first loss."""

import pytest

from twinbench_core.link import Frame, GpioOut, encode

from .run_gpio_checks import ProductFailure
from .run_tx_overflow import validate_old_prefix


def wire(seq):
    return encode(Frame(seq, 100, GpioOut(1, 0, 0, 0)))


@pytest.mark.parametrize("start", [99, 2**32 - 1])
def test_prefix_is_continuous_before_first_loss_including_wrap(start):
    following = (start + 1) % 2**32
    rejected = (start + 2) % 2**32
    assert validate_old_prefix(wire(start) + wire(following), start, rejected) == (2, following, 0)
    assert validate_old_prefix(wire(start) + wire(following)[:10], start, rejected) == (1, start, 10)


@pytest.mark.parametrize("data", [wire(99) + wire(101), wire(99) + wire(100), wire(99) + wire(100)[:10]])
def test_evidence_rejects_gaps_and_complete_or_partial_frames_at_first_loss(data):
    with pytest.raises(ProductFailure):
        validate_old_prefix(data, 99, 100)


def test_empty_prefix_when_first_post_snapshot_frame_is_lost():
    assert validate_old_prefix(b"", 99, 99) == (0, None, 0)
