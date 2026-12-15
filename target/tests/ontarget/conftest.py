"""Synthetic sample inputs for matrix runner tests without a stock checkout."""

import tomllib

import pytest

from . import run_matrix as runner


@pytest.fixture
def registry():
    return tomllib.loads(runner.REGISTRY.read_text())


@pytest.fixture
def matrix_samples(tmp_path, monkeypatch, registry):
    samples = tmp_path / "samples"
    for program in [*registry["programs"], *registry["out_of_scope"]]:
        source = samples / program["source"]
        source.parent.mkdir(parents=True, exist_ok=True)
        entry = "void setup(void) {}" if "mini_fastled" in program["source"] else "int main(void) { return 0; }"
        # load_registry checks that each cited source and Makefile line exists.
        last_line = max((int(ref.rsplit(":", 1)[1]) for ref in program.get("references", [])), default=1)
        source.write_text(entry + "\n" * last_line)
        if preparation := program.get("build_preparation"):
            makefile, line = preparation["reference"].rsplit(":", 1)
            (samples / makefile).write_text("\n" * int(line))
    monkeypatch.setattr(runner, "SAMPLES", samples)
    return samples
