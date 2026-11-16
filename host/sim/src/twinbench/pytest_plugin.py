"""Pytest fixtures and public report adaptation, loaded without runner imports."""

import pytest

_used = pytest.StashKey[bool]()


def _record(item, verdict) -> None:
    item.user_properties[:] = [entry for entry in item.user_properties if entry[0] != "twinbench_verdict"]
    item.user_properties.append(("twinbench_verdict", verdict))


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "twinbench_qemu: run against a reserved QNX guest instead of the POSIX twin")


@pytest.fixture
def bench(request: pytest.FixtureRequest):
    from twinbench.scenario_api import BenchFactory

    request.node.stash[_used] = True
    factory = BenchFactory(
        qemu=request.node.get_closest_marker("twinbench_qemu") is not None,
        name=request.node.name,
        root=request.config.rootpath,
        record=lambda result: _record(request.node, result.verdict.value),
    )
    try:
        yield factory
    finally:
        factory.close()


@pytest.fixture
def sample():
    from twinbench.scenario_api import Samples

    return Samples()


@pytest.fixture
def run_file(request: pytest.FixtureRequest):
    from twinbench.scenario_api import run_file as execute

    request.node.stash[_used] = True

    def run(path, **options):
        options["guest_command"] = request.config.rootpath / options.get("guest_command", "tools/qnx-run.sh")
        return execute(
            request.config.rootpath / path,
            qemu=request.node.get_closest_marker("twinbench_qemu") is not None,
            record=lambda result: _record(request.node, result.verdict.value),
            **options,
        )

    return run


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo):
    report = yield
    if item.stash.get(_used, False) and call.excinfo is not None:
        from twinbench.scenario_api import Inconclusive

        if isinstance(call.excinfo.value, Inconclusive):
            _record(item, "INCONCLUSIVE")
            report.when = "setup"
            report.outcome = "failed"
            report.longrepr = str(call.excinfo.value)
            report.user_properties = list(item.user_properties)
    return report
