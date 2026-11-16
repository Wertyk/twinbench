import {Analyzer} from "./analyzer.js";
import {DeviceCard} from "./devices.js";

const byId = (id) => document.getElementById(id);
const analyzer = new Analyzer(byId("trace-events"), byId("waveforms"), byId("trace-coverage"));
const cards = new Map();
const pending = new Map();
let socket, session = {id: null, ready: false}, cursor = null, requestId = 0, retry = 250;
let transport = false, firstSnapshot = true;

function issue(text) {
  byId("issue").textContent = text ?? "";
  byId("issue").hidden = !text;
}

function showSession() {
  const ready = transport && session.ready;
  const status = byId("session-status");
  status.dataset.status = ready ? "ready" : session.status ?? "waiting";
  status.dataset.sessionId = session.id ?? "";
  status.textContent = !transport ? "INCONCLUSIVE · reconnecting" :
    session.verdict === "INCONCLUSIVE" ? "INCONCLUSIVE · target disconnected" :
    ready ? "Connected · session " + session.id :
    session.status === "connecting" ? "Synchronizing target…" : "Waiting for target";
  byId("session-meta").textContent = ready ? "Target clock · live, incomplete stream" :
    "Controls unlock when the target is ready";
  for (const card of cards.values()) card.availability(ready, !ready);
}

function abandonPending(detail) {
  for (const item of pending.values()) {
    clearTimeout(item.timer);
    item.card.result({code: "INCONCLUSIVE", detail}, item.action, item.fields);
  }
  pending.clear();
}

function send(card, action, fields = {}) {
  if (!transport || !session.ready || card.pending) return;
  const id = "web-" + (++requestId);
  const message = {type: "action", id, session_id: session.id, device: card.device.name, action, ...fields};
  card.pending = true;
  card.availability(true, false);
  card.notice.textContent = "Waiting for model…";
  // This is an interface deadline only; analyzer timing always comes from target t_ns.
  const timer = setTimeout(() => {
    if (!pending.delete(id)) return;
    card.result({code: "INCONCLUSIVE", detail: "Action reply deadline expired"}, action, fields);
    issue("INCONCLUSIVE · action reply deadline expired. Reconnecting for current state.");
    socket.close();
  }, 12000);
  pending.set(id, {card, action, fields, timer});
  socket.send(JSON.stringify(message));
}

function receive(message) {
  if (message.type === "snapshot") {
    if (message.version !== 1) throw new Error("Unsupported board API version");
    const fresh = firstSnapshot || session.id !== message.session.id;
    if (fresh) analyzer.reset(message.session.id, firstSnapshot ?
      "Fresh snapshot; earlier events are unavailable." : "New target session.");
    firstSnapshot = false;
    cursor = message.cursor;
    session = message.session;
    transport = true;
    retry = 250;
    analyzer.setDevices(message.devices);
    cards.clear();
    byId("devices").replaceChildren();
    for (const device of message.devices) {
      const card = new DeviceCard(device, send);
      cards.set(device.name, card);
      byId("devices").append(card.element);
    }
    if (!cards.size) {
      const empty = document.createElement("p");
      empty.className = "empty";
      empty.textContent = "This bench has no configured devices.";
      byId("devices").append(empty);
    }
    byId("device-count").textContent = cards.size + " devices";
    byId("mode").textContent = message.live ? "LIVE OBSERVATION" : "RECORDED RUN";
    issue(session.issue ? "INCONCLUSIVE · " + session.issue : message.last_session ?
      "Previous session " + message.last_session.id + ": INCONCLUSIVE · " +
        (message.last_session.issue ?? "Target connection ended.") : null);
    if (session.verdict === "INCONCLUSIVE") analyzer.incomplete(session.issue ?? "Target disconnected.");
    showSession();
    return;
  }
  if (message.cursor !== undefined) {
    if (cursor !== null && message.cursor !== cursor + 1) throw new Error("Event cursor gap");
    cursor = message.cursor;
  }
  if (message.type === "session") {
    if (message.session.id !== session.id) {
      abandonPending("Target session changed");
      analyzer.reset(message.session.id, "New target session.");
    }
    session = message.session;
    if (!session.ready) abandonPending("Target is not ready");
    if (session.verdict === "INCONCLUSIVE") {
      issue("INCONCLUSIVE · " + (session.issue ?? "Target connection ended."));
      analyzer.incomplete(session.issue ?? "Target disconnected.");
    }
    showSession();
  } else if (message.type === "action_result") {
    const item = pending.get(message.id);
    if (item && message.session_id === session.id) {
      clearTimeout(item.timer);
      pending.delete(message.id);
      item.card.result(message, item.action, item.fields);
      if (message.code !== "OK") issue("INCONCLUSIVE · " + message.code + ": " + message.detail);
    }
  } else if (message.type === "error") {
    issue("INCONCLUSIVE · " + message.code + ": " + message.detail);
  } else if (message.session_id === session.id) {
    if (message.type === "display") cards.get(message.device)?.update(message);
    if (message.type === "frame" || message.type === "i2c_reply") analyzer.accept(message, session.ready);
  }
}

function connect() {
  firstSnapshot = true;
  socket = new WebSocket((location.protocol === "https:" ? "wss://" : "ws://") + location.host + "/ws");
  socket.addEventListener("message", (event) => {
    try {
      receive(JSON.parse(event.data));
    } catch (error) {
      issue("INCONCLUSIVE · " + error.message + ". Reconnecting for a fresh snapshot.");
      analyzer.incomplete("Invalid or missing board event.");
      socket.close();
    }
  });
  socket.addEventListener("close", (event) => {
    transport = false;
    abandonPending("Board connection ended");
    const reason = event.code === 1013 ? "Client fell behind (1013); requesting a fresh snapshot." :
      "Board connection ended; requesting a fresh snapshot.";
    analyzer.incomplete(reason);
    issue("INCONCLUSIVE · " + reason);
    showSession();
    setTimeout(connect, retry);
    retry = Math.min(retry * 2, 3000);
  });
  socket.addEventListener("error", () => {
    issue("INCONCLUSIVE · board transport error. Reconnecting…");
  });
}

byId("clear-trace").addEventListener("click", () =>
  analyzer.reset(session.id, "Trace cleared; earlier events are unavailable."));
let componentDeadline;
try {
  await Promise.race([
    Promise.all(["wokwi-led", "wokwi-pushbutton", "wokwi-servo", "wokwi-lcd1602", "wokwi-pir-motion-sensor"]
      .map((tag) => customElements.whenDefined(tag))),
    new Promise((_, reject) => {
      componentDeadline = setTimeout(() => reject(new Error("Local device components did not load")), 5000);
    }),
  ]);
  connect();
} catch (error) {
  byId("session-status").textContent = "INCONCLUSIVE · page unavailable";
  byId("session-status").dataset.status = "failed";
  issue("INCONCLUSIVE · " + error.message + ". Reload the page to retry.");
} finally {
  clearTimeout(componentDeadline);
}
