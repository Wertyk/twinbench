# Live board verifier

Build the POSIX twin, then run these tests explicitly with installed Google Chrome:

    (cd target && uv run cmake --preset host && uv run cmake --build --preset host)
    uv run pytest host/sim/tests/e2e -v --basetemp="${TMPDIR:-/tmp}/twinbench-e2e"

No Playwright browser install is needed or permitted. The fixture uses
channel="chrome", isolated ephemeral loopback ports and PID-specific cleanup.
Ordinary host checks collect and skip these tests without launching a browser.

The fixture runs the real twinbench-hostsim / tb_core, link, models and
WebSocket server. A test-only client follows the sample's button-to-LED behavior
after actual target EVENT delivery; it does not claim to run the QNX sample.
The analyzer unit case injects deterministic u64 fixtures directly into the JS
renderer to verify nanosecond precision and timeout precedence independently
of network arrival time.

Full-page 1440×900 and 390×844 PNGs are written into pytest's per-test temporary
directories under the chosen --basetemp. They are not repository artifacts.
