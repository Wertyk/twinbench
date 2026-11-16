function node(tag, className, text) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (text !== undefined) element.textContent = text;
  return element;
}

const LABELS = {led: "LED", button: "BUTTON", pir: "PIR", sg90: "SG90", drv8833: "DRV8833",
  sht3x: "SHT3x", bh1750: "BH1750", lcd1602: "LCD1602"};
const ELEMENTS = {led: "wokwi-led", button: "wokwi-pushbutton", pir: "wokwi-pir-motion-sensor",
  sg90: "wokwi-servo", lcd1602: "wokwi-lcd1602"};
const FIELDS = {
  sht3x: [["temperature_c", "Temperature", -45, 130, 0.1, "°C"], ["humidity_pct", "Humidity", 0, 100, 0.1, "%"]],
  bh1750: [["illuminance_lux", "Illuminance", 0, 54612.5, 0.5, "lx"]],
};
const number = (value, suffix = "") => value === null || value === undefined ? "Unknown" :
  Number(value).toLocaleString("en-US", {maximumFractionDigits: 2}) + suffix;

export class DeviceCard {
  constructor(device, send) {
    this.device = device;
    this.send = send;
    this.pending = false;
    this.ready = false;
    this.pressed = device.state?.pressed ?? false;
    this.element = node("article", "device");
    this.element.dataset.device = device.name;
    this.element.dataset.kind = device.kind;
    this.element.setAttribute("aria-label", device.name + " · " + (LABELS[device.kind] ?? device.kind));
    const heading = node("div", "device-head");
    heading.append(node("h3", "", device.name), node("span", "device-kind", LABELS[device.kind] ?? device.kind));
    const config = device.config;
    const binding = config.bus !== undefined ? "I2C " + config.bus + " · 0x" + config.address.toString(16).padStart(2, "0") :
      "GPIO " + [config.pin, ...(config.right_pins ?? []), ...(config.left_pins ?? [])].join(" · ");
    this.visual = node("div", "device-visual");
    if (ELEMENTS[device.kind]) {
      this.part = node(ELEMENTS[device.kind]);
      this.part.setAttribute("aria-hidden", "true");
      this.part.inert = true;
      this.visual.append(this.part);
    } else if (device.kind === "drv8833") {
      this.visual.classList.add("motor-visual");
      this.leftWheel = node("span", "motor-wheel", "—");
      this.rightWheel = node("span", "motor-wheel", "—");
      this.visual.append(this.leftWheel, node("span", "driver-chip", "DRV8833"), this.rightWheel);
    } else {
      this.visual.append(node("div", "sensor-chip", LABELS[device.kind] ?? device.kind));
    }
    this.value = node("p", "device-value");
    this.value.dataset.testid = "device-value";
    if (device.kind === "lcd1602") this.value.classList.add("lcd-lines");
    this.time = node("p", "device-time");
    this.notice = node("p", "device-notice");
    this.controls = node("div", "device-controls");
    this.element.append(heading, node("p", "binding", binding), this.visual, this.value,
      this.time, this.controls, this.notice);
    if (device.kind === "button" || device.kind === "pir") this.addButton();
    if (FIELDS[device.kind]) this.addSliders(FIELDS[device.kind]);
    this.update(device.display);
  }

  addButton() {
    this.button = node("button", "device-action");
    this.button.type = "button";
    this.button.addEventListener("click", () => {
      const action = this.device.kind === "pir" ? "motion" : this.pressed ? "release" : "press";
      this.send(this, action);
    });
    this.controls.append(this.button);
    if (this.device.kind === "button") {
      this.visual.addEventListener("click", () => this.button.click());
      this.visual.style.cursor = "pointer";
    }
  }

  addSliders(fields) {
    this.controls.classList.add("slider-controls");
    for (const [field, title, min, max, step, unit] of fields) {
      const label = node("label", "slider-field");
      const output = node("output");
      const input = node("input");
      input.type = "range";
      input.min = min;
      input.max = max;
      input.step = step;
      input.value = this.device.config[field];
      input.dataset.field = field;
      input.setAttribute("aria-label", title + " for " + this.device.name);
      output.textContent = input.value + " " + unit;
      input.addEventListener("input", () => { output.textContent = input.value + " " + unit; });
      input.addEventListener("change", () => this.send(this, "set", {field, value: Number(input.value)}));
      label.append(node("span", "", title), output, input);
      this.controls.append(label);
    }
  }

  availability(ready, stale) {
    this.ready = ready;
    this.element.classList.toggle("stale", stale);
    this.element.dataset.stale = String(stale);
    for (const control of this.controls.querySelectorAll("button, input")) {
      control.disabled = !ready || this.pending;
    }
    if (this.button) {
      this.button.textContent = this.device.kind === "pir" ? "Trigger motion" :
        this.pressed ? "Release button" : "Press button";
      this.button.setAttribute("aria-pressed", String(this.pressed));
    }
  }

  result(message, action, fields) {
    this.pending = false;
    if (message.code === "OK") {
      if (action === "press" || action === "release") this.pressed = action === "press";
      if (action === "set") this.device.config[fields.field] = fields.value;
    }
    this.notice.textContent = message.code === "OK" ? action === "set" ?
      "Setting accepted · next measurement" : "Intent sent · see INPUT_APPLIED in trace" :
      message.code + " · " + message.detail;
    this.availability(this.ready, this.element.dataset.stale === "true");
  }

  update(display) {
    this.device.display = display;
    const known = display !== null && display !== undefined;
    this.element.dataset.value = known ? String(display.value) : "unknown";
    this.time.textContent = known ? "t_ns " + display.t_ns : "No target observation yet";
    const kind = this.device.kind;
    if (kind === "led") {
      this.part.value = known && display.value;
      this.part.color = "green";
      this.value.textContent = !known ? "Unknown" : display.value ? "HIGH · LED on" : "LOW · LED off";
    } else if (kind === "sg90") {
      const angle = display?.angle_deg;
      this.part.angle = angle ?? 0;
      this.part.style.opacity = angle === null || angle === undefined ? ".35" : "1";
      this.value.textContent = number(angle, "°") + " · " + number(display?.pulse_us, " µs");
      this.notice.textContent = "Commanded angle · no travel simulation";
    } else if (kind === "drv8833") {
      const describe = (motor) => motor ? motor.direction + " · " + number(motor.speed * 100, "%") : "Unknown";
      const arrow = (motor) => ({forward: "↻", reverse: "↺", coast: "○", brake: "■"}[motor?.direction] ?? "—");
      this.value.textContent = "R " + describe(display?.right) + "\nL " + describe(display?.left);
      this.leftWheel.textContent = arrow(display?.left);
      this.rightWheel.textContent = arrow(display?.right);
      this.notice.textContent = "Commanded speed · not RPM";
    } else if (kind === "lcd1602") {
      const lines = display?.lines ?? ["                ", "                "];
      this.part.text = lines.join("");
      this.part.backlight = known && display.backlight;
      this.value.textContent = known ? lines.join("\n") : "Waiting for display data";
      this.notice.textContent = known ? "Backlight " + (display.backlight ? "on" : "off") : "";
    } else if (kind === "sht3x") {
      this.value.textContent = number(display?.temperature_c, " °C") + " / " + number(display?.humidity_pct, " %");
    } else if (kind === "bh1750") {
      this.value.textContent = number(display?.illuminance_lux, " lx");
    } else {
      this.value.textContent = !known ? "Unknown" : display.value ?
        kind === "pir" ? "Motion active" : "Pressed · model intent" :
        kind === "pir" ? "No motion" : "Released · model intent";
      if (kind === "button" && known) {
        this.pressed = display.value;
        this.part.pressed = display.value;
        this.availability(this.ready, this.element.dataset.stale === "true");
      }
    }
  }
}
