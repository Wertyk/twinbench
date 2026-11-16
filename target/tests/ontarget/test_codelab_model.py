"""The codelab sensor must work through the public plugin and the real twin."""

from .run_gpio_checks import ROOT

CODELAB = ROOT / "guide/codelab"


def test_codelab_model_on_twin(run_file):
    result = run_file("guide/codelab/twin.toml", timeout=5)
    assert result.verdict.value == "PASS"


def test_level_protocol_and_setting_on_twin(bench, sample):
    stand = bench("guide/codelab/bench.toml", timeout=5)
    with stand.run(sample.twin()) as run:
        run.twin(name="Read initial level", command="I2C_SENDRECV 1 49 1 1000000000 2 a1")
        run.wait(name="Initial reply", deadline_ms=1000, condition=dict(kind="i2c", bus=1, address=49, status="ok"))
        run.eventually(
            name="Initial level",
            condition=dict(kind="display", device="tank", field="level_mm", op="eq", value=750),
        )
        run.set(name="Fill tank", device="tank", field="level_mm", value=1234)
        run.twin(name="Read changed level", command="I2C_SENDRECV 1 49 1 1000000000 2 a1")
        run.wait(name="Changed reply", deadline_ms=1000, condition=dict(kind="i2c", bus=1, address=49, status="ok"))
        run.eventually(
            name="Changed level",
            after="Read changed level",
            condition=dict(kind="display", device="tank", field="level_mm", op="eq", value=1234),
        )
        run.twin(name="Unsupported command", command="I2C_SENDRECV 1 49 1 1000000000 2 a2")
        run.wait(name="Device NAK", deadline_ms=1000, condition=dict(kind="i2c", bus=1, address=49, status="nak"))
        run.eventually(name="Bad command rejected", condition=dict(kind="i2c", bus=1, address=49, status="nak"))


def test_level_wire_format():
    from twinbench.bench import load_bench
    from twinbench_core.models import CustomI2c

    model = load_bench(CODELAB / "bench.toml")[0].model
    assert isinstance(model, CustomI2c)
    # 750 decimal = 0x02ee: this teaching protocol sends the low byte first.
    assert model.transact(b"\xa1", 2, 1, None).reply == b"\xee\x02"
