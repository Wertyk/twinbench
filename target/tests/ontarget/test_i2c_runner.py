"""Reject incomplete or misleading framework evidence."""

import pytest

from .run_gpio_checks import ProductFailure
from .run_i2c_checks import validate_reply_diagnostics, validate_transfers


def transfer(data, read_len):
    return {
        "event": "frame",
        "direction": "rx",
        "type": "I2C_XFER_REQ",
        "fields": {"bus": 1, "address": 0x44, "stop": 1, "data": data, "read_len": read_len},
    }


def successful_run():
    full = bytes(range(256)).hex() * 2
    return [
        transfer("24005a", 0),
        transfer("", 6),
        transfer("2400", 6),
        transfer(full, 0),
        transfer("", 512),
        transfer(full, 512),
    ]


def test_framework_evidence_requires_exact_phases():
    rows = successful_run()
    assert validate_transfers(rows) == rows


@pytest.mark.parametrize("corruption", ["split", "missing", "extra", "truncated", "wrong_bus", "no_stop"])
def test_framework_evidence_rejects_incomplete_or_changed_transfers(corruption):
    rows = successful_run()
    if corruption == "split":
        rows[2:3] = [transfer("2400", 0), transfer("", 6)]
    elif corruption == "missing":
        rows.pop()
    elif corruption == "extra":
        rows.append(transfer("ff", 0))
    elif corruption == "truncated":
        rows[3]["fields"]["data"] = bytes(range(256)).hex()
    elif corruption == "wrong_bus":
        rows[0]["fields"]["bus"] = 0
    else:
        rows[2]["fields"]["stop"] = 0
    with pytest.raises(ProductFailure):
        validate_transfers(rows)


def test_reply_diagnostics_accept_one_eio_and_no_esrch():
    validate_reply_diagnostics("TB_I2C_REPLY_FAILED errno=5 INCONCLUSIVE\nTB_LINK_CONNECTED\n")


@pytest.mark.parametrize(
    "log",
    [
        "",
        "TB_I2C_REPLY_FAILED errno=3 INCONCLUSIVE\n",
        "TB_I2C_REPLY_FAILED errno=50 INCONCLUSIVE\n",
        "TB_I2C_REPLY_FAILED errno=5 INCONCLUSIVE\nTB_I2C_REPLY_FAILED errno=3 INCONCLUSIVE\n",
        "TB_I2C_REPLY_FAILED errno=5 INCONCLUSIVE\nTB_I2C_REPLY_FAILED errno=5 INCONCLUSIVE\n",
    ],
)
def test_reply_diagnostics_reject_extra_esrch_or_wrong_errno(log):
    with pytest.raises(ProductFailure):
        validate_reply_diagnostics(log)
