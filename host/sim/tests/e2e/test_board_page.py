"""Chrome verifier: real POSIX target path, target-time rendering and reconnects."""

import json
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect

from twinbench_core.link import GpioOut, I2cRequest, Pwm
from twinbench_core.models import Sg90State

from ..test_i2c_board import lcd_message


@pytest.fixture(autouse=True)
def local_network_and_script_errors(page):
    requests, errors = [], []
    page.on("request", lambda request: requests.append(request.url))
    page.on("websocket", lambda ws: requests.append(ws.url))
    page.on("pageerror", lambda error: errors.append(str(error)))
    yield
    assert all(urlsplit(url).hostname == "127.0.0.1" for url in requests), requests
    assert not errors, errors


def open_board(page, web_bench, *, device_count=8):
    page.goto(web_bench.url)
    expect(page.locator("#session-status")).to_have_attribute("data-status", "ready")
    expect(page.locator(".device")).to_have_count(device_count)


@pytest.mark.parametrize("width,height", [(1440, 900), (390, 844)])
def test_button_led_target_time_local_network_and_screenshots(page, web_bench, tmp_path, width, height):
    page.set_viewport_size({"width": width, "height": height})
    requests, sockets, errors = [], [], []
    page.on("request", lambda request: requests.append(request.url))
    page.on("websocket", lambda ws: sockets.append(ws.url))
    page.on("pageerror", lambda error: errors.append(str(error)))
    open_board(page, web_bench)
    led = page.locator('[data-device="led"]')
    expect(led).to_have_attribute("data-value", "false")
    page.locator('[data-device="button"] .device-visual').click()
    expect(led).to_have_attribute("data-value", "true")
    expect(led.locator("wokwi-led")).to_have_js_property("value", True)
    expect(page.locator("#trace-events")).to_contain_text("INPUT_APPLIED")
    frames = web_bench.run(web_bench.frames())
    high = next(
        f for f in reversed(frames) if isinstance(f.payload, GpioOut) and f.payload.pin == 16 and f.payload.level
    )
    row = page.locator('#trace-events tr[data-t-ns="' + str(high.t_ns) + '"]').filter(has_text="GPIO 16")
    expect(row).to_contain_text("HIGH")
    expect(row.locator("td").first).to_have_text(str(high.t_ns))
    expect(led.locator(".device-time")).to_have_text("t_ns " + str(high.t_ns))
    page.get_by_role("button", name="Release button", exact=True).click()
    expect(led).to_have_attribute("data-value", "false")
    if width == 390:
        expect(page.locator("#trace-events")).to_contain_text("LOW")
        table_window = page.locator(".trace-scroll")
        assert table_window.evaluate("el => el.scrollWidth <= el.clientWidth"), "Horizontal trace overflow"
        bounds = table_window.bounding_box()
        assert bounds is not None
        for index in (0, 2, 3, 4):
            cell = page.locator("#trace-events tr").last.locator("td").nth(index)
            expect(cell).to_be_visible()
            box = cell.bounding_box()
            assert box is not None
            assert bounds["x"] <= box["x"]
            assert box["x"] + box["width"] <= bounds["x"] + bounds["width"]
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), "Horizontal page overflow"
    assert page.locator("html").get_attribute("lang") == "en"
    assert not errors, errors
    assert requests and sockets
    assert all(urlsplit(url).hostname == "127.0.0.1" for url in requests + sockets), requests + sockets
    assert any("/vendor/@wokwi/elements/1.9.2/" in url for url in requests)
    page.screenshot(path=str(tmp_path / f"twinbench-{width}x{height}.png"), full_page=True)


def test_actuators_sensors_lcd_and_session_bound_slider_messages(page, web_bench):
    actions = []

    def websocket(ws):
        ws.on("framesent", lambda raw: actions.append(json.loads(raw)))

    page.on("websocket", websocket)
    open_board(page, web_bench)
    for command in (
        "PWM_SETUP 18 1024 50 1",
        "PWM_DUTY 18 76",
        "SELECT 1 1",
        "SELECT 2 1",
        "SELECT 3 1",
        "SELECT 4 1",
        "PWM_SETUP 12 1024 100 1",
        "PWM_DUTY 12 512",
        "WRITE 1 1",
        "WRITE 4 1",
    ):
        web_bench.run(web_bench.command(command))
    servo_angle = Sg90State(pwm=Pwm(18, 1024, 76, 50, 1)).angle_deg
    expect(page.locator('[data-device="servo"] wokwi-servo')).to_have_js_property("angle", servo_angle)
    expect(page.locator('[data-device="motor"] .device-value')).to_have_text("R forward · 50%\nL forward · 50%")
    for label in ("Temperature for climate", "Humidity for climate", "Illuminance for light"):
        slider = page.get_by_role("slider", name=label, exact=True)
        slider.focus()
        slider.press("ArrowRight")
        expect(slider).to_be_enabled()
    snapshot = web_bench.run(web_bench.snapshot())
    config = {d["name"]: d["config"] for d in snapshot["devices"]}
    assert config["climate"]["temperature_c"] == 25.1
    assert config["climate"]["humidity_pct"] == 50.1
    assert config["light"]["illuminance_lux"] == 100.5
    settings = [action for action in actions if action["action"] == "set"]
    assert len(settings) == 3 and all(action["session_id"] == snapshot["session"]["id"] for action in settings)
    web_bench.run(web_bench.transaction("I2C_SENDRECV 1 68 1 1000000000 6 2c06"))
    web_bench.run(web_bench.transaction("I2C_SENDRECV 1 35 1 1000000000 2 10"))
    lcd_seq, _ = web_bench.run(web_bench.transaction("I2C_SEND 1 39 1 1000000000 " + lcd_message().hex()))
    expect(page.locator('[data-device="climate"] .device-value')).to_contain_text("25.1")
    expect(page.locator('[data-device="light"] .device-value')).to_have_text("100.83 lx")
    expect(page.locator('[data-device="lcd"] .device-value')).to_have_text("Hello           \nTwinBench       ")
    expect(page.locator('[data-device="lcd"] wokwi-lcd1602')).to_have_js_property(
        "text", "Hello           TwinBench       "
    )
    expect(page.locator('#trace-events tr[data-request-seq="' + str(lcd_seq) + '"]')).to_have_count(2)
    expect(page.locator("#trace-events")).to_contain_text("I2C 1 / 0x27")
    frames = web_bench.run(web_bench.frames())
    request = next(f for f in frames if isinstance(f.payload, I2cRequest) and f.seq == lcd_seq)
    for index in (0, 1):
        expect(page.locator('#trace-events tr[data-request-seq="' + str(lcd_seq) + '"]').nth(index)).to_have_attribute(
            "data-t-ns", str(request.t_ns)
        )
    page.get_by_role("button", name="Trigger motion", exact=True).click()
    expect(page.locator('[data-device="motion"] .device-value')).to_have_text("Motion active")


def test_target_disconnect_and_new_session_without_navigation(page, web_bench):
    open_board(page, web_bench)
    page.evaluate("window.testDocumentMarker = 'same document'")
    web_bench.run(web_bench.stop_target())
    expect(page.locator("#session-status")).to_contain_text("INCONCLUSIVE")
    expect(page.get_by_role("button", name="Press button", exact=True)).to_be_disabled()
    expect(page.locator('[data-device="led"]')).to_have_attribute("data-stale", "true")
    web_bench.run(web_bench.start_target())
    expect(page.locator("#session-status")).to_have_attribute("data-session-id", "2")
    expect(page.locator("#session-status")).to_have_attribute("data-status", "ready")
    expect(page.locator("#issue")).to_contain_text("Previous session 1: INCONCLUSIVE")
    assert page.evaluate("window.testDocumentMarker") == "same document"
    page.get_by_role("button", name="Press button", exact=True).click()
    expect(page.locator('[data-device="led"]')).to_have_attribute("data-value", "true")


def test_1013_reconnect_takes_fresh_snapshot_and_discards_old_trace(page, web_bench):
    open_board(page, web_bench)
    web_bench.run(web_bench.command("WRITE 16 1"))
    expect(page.locator('[data-device="led"]')).to_have_attribute("data-value", "true")
    expect(page.locator("#trace-events")).to_contain_text("HIGH")
    with page.expect_websocket(lambda ws: ws.url.endswith("/ws")):
        web_bench.run(web_bench.lag_client())
    expect(page.locator("#trace-events tr")).to_have_count(0)
    expect(page.locator("#trace-coverage")).to_contain_text("Fresh snapshot; earlier events are unavailable.")
    expect(page.locator("#session-status")).to_have_attribute("data-status", "ready")
    expect(page.locator('[data-device="led"]')).to_have_attribute("data-value", "true")


def test_led_button_tracks_fit_wave_window_and_desktop_viewport(page, led_button_bench, tmp_path):
    page.set_viewport_size({"width": 1440, "height": 900})
    open_board(page, led_button_bench, device_count=2)
    page.get_by_role("button", name="Press button", exact=True).click()
    expect(page.locator('[data-device="led"]')).to_have_attribute("data-value", "true")
    expect(page.locator('.wave-row[data-trace-device="button"][data-pin="20"] svg path')).to_have_count(1)
    expect(page.locator(".wave-label")).to_have_text(["led · GPIO16", "button · GPIO20"])
    led_track = page.locator('.wave-row[data-trace-device="led"][data-pin="16"]')
    high = led_track.locator(".wave-last-level")
    expect(high).to_have_attribute("aria-label", "HIGH")
    segment = high.bounding_box()
    plot = led_track.locator("svg").bounding_box()
    assert segment is not None and plot is not None
    assert segment["height"] > 0 and segment["width"] > 24
    right = plot["x"] + plot["width"]
    assert plot["x"] <= segment["x"] < right - 24
    assert plot["y"] <= segment["y"]
    assert segment["y"] + segment["height"] <= plot["y"] + plot["height"]
    assert abs(segment["x"] + segment["width"] - right) <= 1
    window = page.locator(".wave-tracks")
    bounds = window.bounding_box()
    assert bounds is not None
    assert window.evaluate("el => el.scrollHeight === el.clientHeight")
    assert page.evaluate("scrollY") == 0
    for name, pin in (("led", 16), ("button", 20)):
        row = page.locator(f'.wave-row[data-trace-device="{name}"][data-pin="{pin}"]')
        expect(row).to_have_count(1)
        box = row.bounding_box()
        assert box is not None
        assert 0 <= bounds["y"] <= box["y"]
        assert box["y"] + box["height"] <= bounds["y"] + bounds["height"] <= 900
    page.screenshot(path=tmp_path / "led-button-analyzer-1440x900.png", full_page=False)


def test_analyzer_exact_u64_times_gpio_pwm_i2c_and_timeout_precedence(page, web_bench):
    open_board(page, web_bench)
    result = page.evaluate("""async () => {
      const {Analyzer, targetDelta} = await import('/analyzer.js');
      const div = document.createElement('div');
      div.innerHTML = '<table><tbody></tbody></table>';
      const waves = document.createElement('div'), note = document.createElement('p');
      const analyzer = new Analyzer(div.querySelector('tbody'), waves, note);
      analyzer.setDevices([
        {name:'led',kind:'led',config:{pin:16}},
        {name:'button',kind:'button',config:{pin:20}}
      ]);
      analyzer.reset(7, 'Test fixture');
      const base = 9223372036854775825n;
      const frame = (offset, frame_type, payload, seq=1) => analyzer.accept({
        type:'frame', session_id:7, t_ns:String(base+BigInt(offset)), frame_type, payload, seq
      }, true);
      frame(0, 'GPIO_OUT', {pin:16, level:0, select:1, pull:0});
      frame(3, 'GPIO_OUT', {pin:16, level:1, select:1, pull:0});
      frame(4, 'GPIO_IN', {pin:20, level:0});
      frame(5, 'NOTICE', {kind:1, pin:20, level:0, related_seq:1});
      frame(6, 'PWM', {pin:18, duty:76, range:1024, frequency_hz:50, mode:1});
      frame(7, 'I2C_XFER_REQ', {bus:1, address:68, stop:1, read_len:6, data:'2c06'}, 81);
      analyzer.accept({type:'i2c_reply',session_id:7,seq:81,t_ns:String(base+8n),
        payload:{status:0,data:'6666938000a2'}}, true);
      frame(9, 'NOTICE', {kind:2,pin:255,level:0,related_seq:81});
      analyzer.accept({type:'i2c_reply',session_id:7,seq:81,t_ns:String(base+10n),
        payload:{status:0,data:'6666938000a2'}}, true);
      analyzer.render();
      const axis = () => [...waves.querySelectorAll('.wave-axis span')].map(el=>el.textContent);
      const tails = () => [...waves.querySelectorAll('.wave-last-level')].map(el=>
        [el.getAttribute('aria-label'),el.getAttribute('x'),el.getAttribute('width')]);
      const result = {delta:targetDelta(String(base+3n),String(base)),
        rows:[...div.querySelectorAll('tbody tr')].map(tr=>[...tr.cells].map(td=>td.textContent)),
        labels:[...waves.querySelectorAll('.wave-label')].map(el=>el.textContent),
        paths:[...waves.querySelectorAll('path')].map(path=>path.getAttribute('d')),
        axis:axis(),tails:tails()};
      analyzer.reset(7, 'Single baseline');
      frame(0, 'GPIO_OUT', {pin:16, level:1, select:1, pull:0});
      analyzer.render();
      result.baseline = {axis:axis(),tails:tails()};
      analyzer.reset(7, 'Proportional padding');
      frame(0, 'GPIO_OUT', {pin:16, level:0, select:1, pull:0});
      frame(8000, 'GPIO_OUT', {pin:16, level:1, select:1, pull:0});
      analyzer.render();
      result.wide = {axis:axis(),tails:tails()};
      return result;
    }""")
    assert result["delta"] == "3"
    assert result["rows"][0][:2] == ["9223372036854775825", "—"]
    assert result["rows"][1][:4] == ["9223372036854775828", "3", "GPIO 16", "EDGE"]
    assert "M 0 27 H 2 V 5" in result["paths"]
    assert result["axis"] == ["t_ns 9223372036854775825", "t_ns 9223372036854776835"]
    assert result["tails"] == [["HIGH", "2", "998"], ["LOW", "4", "996"]]
    assert result["baseline"] == {
        "axis": ["t_ns 9223372036854775825", "t_ns 9223372036854776825"],
        "tails": [["HIGH", "0", "1000"]],
    }
    assert result["wide"] == {
        "axis": ["t_ns 9223372036854775825", "t_ns 9223372036854785825"],
        "tails": [["HIGH", "800", "200"]],
    }
    assert result["labels"] == ["led · GPIO16", "button · GPIO20"]
    assert [row[3] for row in result["rows"]][2:] == [
        "INPUT_APPLIED",
        "PWM",
        "REQUEST",
        "REPLY · TARGET TIMEOUT",
        "TARGET TIMEOUT",
        "LATE REPLY · TIMEOUT retained",
    ]
    assert result["rows"][4][2] == "I2C 1 / 0x44"
    assert result["rows"][4][4] == "seq 81 · TX 2c06 · read 6 B · STOP"
