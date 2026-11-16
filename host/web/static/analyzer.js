const LIMIT = 256;
const NS = "http://www.w3.org/2000/svg";
const MIN_WAVE_PADDING_NS = 1_000n;

export function targetDelta(current, previous) {
  return (BigInt(current) - BigInt(previous)).toString();
}

export class Analyzer {
  constructor(events, waves, coverage) {
    this.body = events;
    this.waves = waves;
    this.coverage = coverage;
    this.rows = [];
    this.tracks = [];
    this.requests = new Map();
    this.session = null;
    this.note = "Live window only. No completeness verdict.";
    this.scheduled = false;
  }

  setDevices(devices) {
    this.tracks = devices.flatMap((device) => {
      const config = device.config;
      if (!Number.isInteger(config.pin)) return [];
      const input = device.kind === "button" || device.kind === "pir";
      return [config.pin, ...(config.right_pins ?? []), ...(config.left_pins ?? [])].map((pin) => ({
        device: device.name, pin, channel: (input ? "IN " : "OUT ") + pin,
        label: device.name + " · GPIO" + pin,
      }));
    });
    this.renderSoon();
  }

  reset(session, reason) {
    this.session = session;
    this.rows = [];
    this.requests.clear();
    this.note = reason + " Live window only; no completeness verdict.";
    this.renderSoon();
  }

  incomplete(reason) {
    this.note = "INCONCLUSIVE · " + reason + " Trace is incomplete.";
    this.renderSoon();
  }

  accept(message, ready) {
    if (message.session_id !== this.session) return;
    const p = message.payload;
    let row;
    if (message.type === "i2c_reply") {
      const request = this.requests.get(message.seq);
      row = {
        signal: request?.signal ?? "I2C ?",
        event: "REPLY " + (["OK", "NAK", "TIMEOUT"][p.status] ?? "UNKNOWN"),
        detail: "seq " + message.seq + " · RX " + (p.data || "—") + " · host transmission",
        requestSeq: message.seq,
      };
      if (request?.timedOut) row.event = "LATE REPLY · TIMEOUT retained";
    } else if (message.type === "frame") {
      if (message.frame_type === "GPIO_OUT") {
        const channel = "OUT " + p.pin;
        const previous = this.rows.findLast((item) => item.channel === channel);
        row = {
          channel, level: p.level,
          signal: "GPIO " + p.pin,
          event: !previous ? "BASELINE" : p.level === previous.level ? "STATE" : "EDGE",
          detail: (p.level === 2 ? "RELEASE" : p.level ? "HIGH" : "LOW") +
            " · select " + p.select + " · pull " + p.pull +
            (!ready ? " · initialization" : ""),
        };
      } else if (message.frame_type === "PWM") {
        row = {
          signal: "GPIO " + p.pin, event: "PWM",
          detail: p.duty + "/" + p.range + " · " + p.frequency_hz + " Hz · " +
            ({1: "MS", 2: "BALANCED"}[p.mode] ?? "unknown mode"),
        };
      } else if (message.frame_type === "I2C_XFER_REQ") {
        const signal = "I2C " + p.bus + " / 0x" + p.address.toString(16).padStart(2, "0");
        row = {
          signal, event: "REQUEST", requestSeq: message.seq,
          detail: "seq " + message.seq + " · TX " + (p.data || "—") + " · read " + p.read_len +
            " B · " + (p.stop ? "STOP" : "no STOP"),
        };
        this.requests.set(message.seq, {signal, timedOut: false});
        if (this.requests.size > LIMIT) this.requests.delete(this.requests.keys().next().value);
      } else if (message.frame_type === "NOTICE") {
        if (p.kind === 1) {
          row = {
            channel: "IN " + p.pin, level: p.level, signal: "GPIO " + p.pin, event: "INPUT_APPLIED",
            detail: (p.level === 2 ? "RELEASE" : p.level ? "HIGH" : "LOW") + " · seq " + p.related_seq,
          };
        } else if (p.kind === 2) {
          const request = this.requests.get(p.related_seq);
          if (request) request.timedOut = true;
          for (const item of this.rows) {
            if (item.requestSeq === p.related_seq && item.event.startsWith("REPLY")) {
              item.event = "REPLY · TARGET TIMEOUT";
            }
          }
          row = {
            signal: request?.signal ?? "I2C ?", event: "TARGET TIMEOUT", requestSeq: p.related_seq,
            detail: "seq " + p.related_seq + " · target deadline expired",
          };
        } else {
          row = {signal: "NOTICE", event: "NOTICE " + p.kind, detail: "seq " + p.related_seq};
        }
      }
    }
    if (!row) return;
    row.t_ns = message.t_ns;
    // Absolute u64 timestamps stay strings. Only bounded drawing coordinates become numbers.
    BigInt(row.t_ns);
    this.rows.push(row);
    if (this.rows.length > LIMIT) this.rows.shift();
    this.renderSoon();
  }

  renderSoon() {
    if (this.scheduled) return;
    this.scheduled = true;
    requestAnimationFrame(() => {
      this.scheduled = false;
      this.render();
    });
  }

  render() {
    this.coverage.textContent = "Session " + (this.session ?? "—") + " · " + this.note;
    const fragment = document.createDocumentFragment();
    let previous = null;
    for (const row of this.rows) {
      const tr = document.createElement("tr");
      tr.dataset.tNs = row.t_ns;
      if (row.requestSeq !== undefined) tr.dataset.requestSeq = row.requestSeq;
      const values = [row.t_ns, previous === null ? "—" : targetDelta(row.t_ns, previous),
        row.signal, row.event, row.detail];
      values.forEach((value) => {
        const td = document.createElement("td");
        td.textContent = value;
        td.title = value;
        tr.append(td);
      });
      previous = row.t_ns;
      fragment.append(tr);
    }
    const atBottom = this.body.parentElement.parentElement.scrollTop +
      this.body.parentElement.parentElement.clientHeight >= this.body.parentElement.parentElement.scrollHeight - 30;
    this.body.replaceChildren(fragment);
    if (atBottom) this.body.parentElement.parentElement.scrollTop = this.body.parentElement.parentElement.scrollHeight;
    this.renderWaves();
  }

  renderWaves() {
    this.waves.replaceChildren();
    if (!this.tracks.length) {
      const empty = document.createElement("p");
      empty.className = "trace-note";
      empty.textContent = "No GPIO devices configured. I2C transactions appear in the event log.";
      this.waves.append(empty);
      return;
    }
    const times = this.rows.length ? this.rows.map((row) => BigInt(row.t_ns)) : [0n];
    const start = times.reduce((a, b) => a < b ? a : b);
    const latest = times.reduce((a, b) => a > b ? a : b);
    // Padding keeps the last transition visible; it is not another observation.
    const quarter = (latest - start) / 4n;
    const end = latest + (quarter > MIN_WAVE_PADDING_NS ? quarter : MIN_WAVE_PADDING_NS);
    const span = end - start;
    const axis = document.createElement("div");
    axis.className = "wave-axis";
    for (const time of [start, end]) {
      const label = document.createElement("span");
      label.textContent = "t_ns " + time;
      axis.append(label);
    }
    if (this.rows.length) this.waves.append(axis);
    const tracks = document.createElement("div");
    tracks.className = "wave-tracks";
    tracks.setAttribute("aria-label", "Device GPIO tracks");
    tracks.tabIndex = 0;
    for (const track of this.tracks) {
      const points = this.rows.filter((row) => row.channel === track.channel)
        .toSorted((a, b) => BigInt(a.t_ns) < BigInt(b.t_ns) ? -1 : BigInt(a.t_ns) > BigInt(b.t_ns) ? 1 : 0);
      const row = document.createElement("div");
      row.className = "wave-row";
      row.dataset.traceDevice = track.device;
      row.dataset.pin = track.pin;
      const label = document.createElement("span");
      label.className = "wave-label";
      label.textContent = track.label;
      label.title = track.label;
      row.append(label);
      if (!points.length) {
        const empty = document.createElement("span");
        empty.className = "wave-empty";
        empty.textContent = track.channel.startsWith("IN ") ?
          "No INPUT_APPLIED observation" : "No GPIO_OUT observation";
        row.append(empty);
        tracks.append(row);
        continue;
      }
      const svg = document.createElementNS(NS, "svg");
      svg.setAttribute("viewBox", "0 0 1000 32");
      svg.setAttribute("preserveAspectRatio", "none");
      svg.setAttribute("aria-label", track.label + " target waveform");
      const path = document.createElementNS(NS, "path");
      let d = "", lastX = 0, lastY = 0;
      for (const point of points) {
        const x = Number((BigInt(point.t_ns) - start) * 1000n / span);
        const y = point.level === 2 ? 16 : point.level ? 5 : 27;
        d += d ? " H " + x + " V " + y : "M " + x + " " + y;
        lastX = x;
        lastY = y;
      }
      path.setAttribute("d", d);
      const tail = document.createElementNS(NS, "rect");
      tail.setAttribute("class", "wave-last-level");
      tail.setAttribute("aria-label", points.at(-1).level === 2 ? "RELEASE" : points.at(-1).level ? "HIGH" : "LOW");
      tail.setAttribute("x", lastX);
      tail.setAttribute("y", lastY - 0.75);
      tail.setAttribute("width", 1000 - lastX);
      tail.setAttribute("height", 1.5);
      svg.append(path, tail);
      row.append(svg);
      tracks.append(row);
    }
    this.waves.append(tracks);
    if (this.tracks.length > 10) {
      const hint = document.createElement("p");
      hint.className = "trace-note";
      hint.textContent = this.tracks.length + " GPIO tracks · scroll for more";
      this.waves.append(hint);
    }
  }
}
