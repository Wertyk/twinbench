"""Registry validation and pure compatibility decisions for the test runner."""

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path


class MatrixError(ValueError):
    """The matrix's own specification or evidence is inconsistent."""


@dataclass(slots=True, frozen=True)
class Evidence:
    built: bool = True
    infrastructure: str = ""
    failure: str = ""
    exchange: bool = False
    observed: bool = False
    exit_code: int | None = None
    scenario: str = ""
    target_stamped: bool = False
    clean: bool = False


def status(program, evidence: Evidence):
    verdict, reason = _status(program, evidence)
    preparation = program.get("build_preparation")
    if preparation:
        directories = ", ".join(preparation["directories"])
        reason += (
            f"; Build preparation: mkdir -p {directories} before make"
            f" ({preparation['reason']}; {preparation['reference']})"
        )
    return verdict, reason


def _status(program, evidence: Evidence):
    """A stand failure invalidates a compatibility claim, including earlier checks."""
    if evidence.infrastructure:
        reason = evidence.infrastructure
        if evidence.failure and evidence.failure not in reason:
            reason += "; " + evidence.failure
        return "INCONCLUSIVE", reason
    if not evidence.clean:
        return "INCONCLUSIVE", "GUEST_CLEANUP_UNCONFIRMED"
    if not evidence.built:
        return "FAIL", evidence.failure or "Stock make failed; see build transcript"
    if evidence.exit_code is not None and (evidence.exit_code < 0 or evidence.exit_code >= 128):
        reason = f"Abnormal program termination (signal/exit status {evidence.exit_code})"
        return "FAIL", reason + (f"; {evidence.failure}" if evidence.failure else "")
    if evidence.failure:
        return "FAIL", evidence.failure
    if evidence.exit_code is not None and evidence.exit_code not in program["exit_codes"]:
        return "FAIL", f"Unexpected program exit {evidence.exit_code}"
    if program["scenario"]:
        if evidence.scenario == "PASS" and evidence.target_stamped:
            if program.get("partial_reason"):
                return "PARTIAL", "Model scenario confirms a limited subset; " + program["partial_reason"]
            return "PASS", "Observed device behavior confirmed by model checks using target timestamps"
        if evidence.scenario == "FAIL":
            return "FAIL", "Device-model scenario failed; see target-stamped checks"
        return "INCONCLUSIVE", "Model scenario has incomplete target evidence"
    if evidence.scenario:
        raise MatrixError("a program without a model cannot receive a scenario verdict")
    if not evidence.exchange:
        return "FAIL", "Observed exchange differs from the pinned source expectations"
    if not evidence.observed:
        return "INCONCLUSIVE", "Program lifetime was not observed to the specified deadline/exit"
    lifetime = program["exit_reason"] if evidence.exit_code is not None else f"Alive for {program['observe_seconds']} s"
    return "PARTIAL", f"{lifetime}; expected exchange observed; missing {program['missing_model']} model"


def exchange_matches(program, rows):
    """Require every registered operation, not merely any traffic on the link."""
    frames = [row for row in rows if row.get("event") == "frame" and row.get("direction") == "rx"]
    for kind, key in (("GPIO_OUT", "gpio"), ("I2C_XFER_REQ", "i2c"), ("PWM", "pwm")):
        actual = [row["fields"] for row in frames if row.get("type") == kind]
        for expected in program[key]:
            if not any(all(fields.get(k) == v for k, v in expected.items()) for fields in actual):
                return False
        if key == "i2c":
            if any(
                not any(all(fields.get(k) == v for k, v in item.items()) for item in program[key]) for fields in actual
            ):
                return False
            for frame in (r for r in frames if r.get("type") == kind):
                if not any(
                    r.get("direction") == "tx"
                    and r.get("type") == "I2C_XFER_RESP"
                    and r.get("seq") == frame["seq"]
                    and r["fields"].get("status") == 1
                    for r in rows
                ):
                    return False
        if actual:
            binding = ("bus", "address") if key == "i2c" else ("pin",)
            allowed = {tuple(item[k] for k in binding) for item in program[key]}
            if any(tuple(item.get(k) for k in binding) not in allowed for item in actual):
                return False
    return True


def discover_programs(samples: Path):
    # mini_fastled supplies main() in its library; its clients define setup().
    return {
        str(path.relative_to(samples))
        for path in samples.rglob("*.c")
        if path.relative_to(samples).parts[0] != "common"
        and re.search(r"\b(?:main|setup)\s*\([^;{}]*\)\s*\{", path.read_text())
    }


def validate_registry(registry, discovered):
    programs, excluded = registry["programs"], registry["out_of_scope"]
    if len(programs) != 21 or sum(p["bus"] == "GPIO" for p in programs) != 12:
        raise MatrixError("registry must contain 12 GPIO and 9 I2C programs")
    if sum(p["bus"] == "I2C" for p in programs) != 9 or len(excluded) != 7:
        raise MatrixError("registry must contain 9 I2C and 7 excluded SPI programs")
    sources = [p["source"] for p in [*programs, *excluded]]
    if len(set(sources)) != len(sources) or set(sources) != discovered:
        raise MatrixError("registry/tree mismatch: " + str(sorted(set(sources) ^ discovered)))
    if len({p["name"] for p in programs}) != len(programs):
        raise MatrixError("duplicate program names")
    if sum(bool(p["scenario"]) for p in programs) != 17:
        raise MatrixError("exactly seventeen programs must use device-model scenarios")
    for program in programs:
        preparation = program.get("build_preparation")
        if preparation:
            if not preparation["reason"] or not preparation["directories"]:
                raise MatrixError("build preparation needs directories and a reason")
            for directory in preparation["directories"]:
                path = Path(directory)
                if path.is_absolute() or ".." in path.parts or not path.is_relative_to("build/aarch64le-debug"):
                    raise MatrixError("build preparation must stay in the program's debug build directory")
            if not re.fullmatch(re.escape(program["directory"]) + r"/Makefile:[1-9][0-9]*", preparation["reference"]):
                raise MatrixError("build preparation must cite the program Makefile line")
        if bool(program["scenario"]) == bool(program["missing_model"]):
            raise MatrixError("each program needs a scenario or a missing-model explanation")
        if not program["references"] or not any(program[k] for k in ("gpio", "i2c", "pwm")):
            raise MatrixError("expected exchanges and source references are mandatory")
        if not 0 < program["observe_seconds"] <= 30:
            raise MatrixError("observation must be bounded")
        for field in ("source", "directory", "binary", "scenario"):
            path = Path(program[field])
            if path.is_absolute() or ".." in path.parts:
                raise MatrixError("registry paths must be relative")
    if any(not p["reason"] for p in excluded):
        raise MatrixError("out-of-scope programs need reasons")


def load_registry(path: Path, samples: Path):
    registry = tomllib.loads(path.read_text())
    validate_registry(registry, discover_programs(samples))
    for p in registry["programs"]:
        if p.get("build_preparation"):
            file, line = p["build_preparation"]["reference"].rsplit(":", 1)
            if int(line) > len((samples / file).read_text().splitlines()):
                raise MatrixError("invalid build preparation source reference")
        for ref in p["references"]:
            file, line = ref.rsplit(":", 1)
            if file != p["source"] or not 1 <= int(line) <= len((samples / file).read_text().splitlines()):
                raise MatrixError("invalid stock source reference")
    return registry


def validate_model_scenario(program, scenario):
    """A compatibility row must exercise its own device, not a passing substitute."""
    from twinbench_core.models import Pcf8591, Relay, RgbLed, RotaryEncoder, SevenSegment, Sn3218a

    if scenario.target != "qemu" or not scenario.devices or not scenario.checks:
        raise MatrixError("PASS requires a qemu scenario with devices and assertions")
    expected = (
        Pcf8591
        if program["name"] in ("pcf8591-10kpot", "pcf8591-10kpot-led-control", "pcf8591-ggboard")
        else Sn3218a
        if program["name"] == "sn3218a-rgb-led"
        else Relay
        if program["name"] == "eletromagnet-relay"
        else SevenSegment
        if program["name"] == "7-segment-display"
        else RgbLed
        if program["name"] == "led-rgb-4-wire"
        else RotaryEncoder
        if program["name"] == "rotary-encoder"
        else None
    )
    if expected is None:
        return
    devices = {device.name for device in scenario.devices if isinstance(device.model, expected)}
    if (
        not devices
        or scenario.program is None
        or scenario.program.sample != program["name"]
        or (expected in (Pcf8591, Sn3218a, RotaryEncoder) and not scenario.program.output_contains)
        or not any(
            check.condition.kind == "display" and check.condition.get("device") in devices for check in scenario.checks
        )
    ):
        raise MatrixError("PASS requires this program's device model, reading assertions and program output checks")
