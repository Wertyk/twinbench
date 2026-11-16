#include "tb_core_internal.h"

enum { TARGET_CAPABILITIES = TB_CAP_GPIO | TB_CAP_PWM | TB_CAP_I2C | TB_CAP_PHYS | TB_CAP_FAULT };

static void drop_frame(tb_core_t *core) {
    if (core->dropped != UINT32_MAX) ++core->dropped;
}

/* Count pre-HELLO observations and failed enqueues as dropped. */
static tb_status_t send_frame(tb_core_t *core, tb_link_frame_t *frame, uint64_t t_ns,
                              uint32_t capability) {
    if (!core->connected) {
        drop_frame(core);
        return TB_EIO;
    }
    if ((core->capabilities & capability) != capability) return TB_EIO;
    frame->version = TB_LINK_VERSION;
    frame->t_ns = t_ns;
    if (frame->type != TB_LINK_TIME_SYNC) frame->seq = core->next_seq++;
    if (core->ports.link_send(core->ports.context, frame) != TB_OK) {
        drop_frame(core);
        return TB_EIO;
    }
    return TB_OK;
}

static uint8_t input_level(const tb_pin_t *pin) {
    if (pin->fault == TB_FAULT_STUCK_LOW) return TB_INPUT_LOW;
    if (pin->fault == TB_FAULT_STUCK_HIGH) return TB_INPUT_HIGH;
    if (pin->fault == TB_FAULT_DISCONNECT) return (uint8_t)(pin->pull == TB_PULL_UP);
    return pin->driven ? pin->input : (uint8_t)(pin->pull == TB_PULL_UP);
}

static uint8_t output_level(const tb_pin_t *pin) {
    if (pin->fault == TB_FAULT_STUCK_HIGH) return TB_INPUT_HIGH;
    if (pin->fault == TB_FAULT_STUCK_LOW || pin->fault == TB_FAULT_DISCONNECT) return TB_INPUT_LOW;
    return pin->latch;
}

static uint8_t trigger_level(const tb_pin_t *pin) {
    return pin->select == TB_SELECT_OUTPUT ? output_level(pin) : TB_INPUT_LOW;
}

static void deliver_edge(tb_core_t *core, uint8_t pin, uint8_t before, uint64_t t_ns) {
    const tb_pin_t *state = &core->pins[pin];
    uint8_t level = input_level(state);
    if (state->select != TB_SELECT_INPUT || !state->registered || before == level) return;
    uint8_t edge = level == TB_INPUT_HIGH ? TB_EDGE_RISING : TB_EDGE_FALLING;
    if ((state->event.edges & edge) == 0u) return;
    tb_event_t event = {.owner = state->event.owner, .token = state->event.token,
                        .t_ns = t_ns, .pin = pin, .edge = edge, .level = level};
    (void)core->ports.deliver_event(core->ports.context, &event);
}

static void send_gpio(tb_core_t *core, uint8_t pin, uint64_t t_ns, uint32_t capability) {
    const tb_pin_t *state = &core->pins[pin];
    tb_link_frame_t frame = {.type = TB_LINK_GPIO_OUT};
    frame.payload.gpio_out = (tb_link_gpio_out_t){pin, output_level(state), state->select, state->pull};
    send_frame(core, &frame, t_ns, capability);
}

static void send_pwm(tb_core_t *core, uint8_t pin, uint64_t t_ns, uint32_t capability) {
    tb_link_frame_t frame = {.type = TB_LINK_PWM};
    frame.payload.pwm = core->pins[pin].pwm;
    send_frame(core, &frame, t_ns, capability);
}

static void send_input_notice(tb_core_t *core, uint8_t pin, uint64_t t_ns, uint32_t related_seq) {
    if (core->pins[pin].fault != TB_FAULT_CLEAR) return;
    tb_link_frame_t frame = {.type = TB_LINK_NOTICE};
    frame.payload.notice = (tb_link_notice_t){TB_NOTICE_INPUT_APPLIED, pin,
                                            input_level(&core->pins[pin]), related_seq};
    send_frame(core, &frame, t_ns, TB_CAP_GPIO);
}

static void commit_input(tb_core_t *core, uint8_t pin, uint8_t level, uint8_t before,
                         uint64_t t_ns, uint32_t related_seq) {
    tb_pin_t *state = &core->pins[pin];
    state->driven = level != TB_INPUT_RELEASE;
    if (state->driven) state->input = level;
    deliver_edge(core, pin, before, t_ns);
    send_input_notice(core, pin, t_ns, related_seq);
}

static void apply_input(tb_core_t *core, uint8_t pin, uint8_t level, uint64_t t_ns,
                        uint32_t related_seq) {
    tb_pin_t *state = &core->pins[pin];
    if (state->fault != TB_FAULT_CLEAR) {
        state->pending_input = level;
        state->pending_input_seq = related_seq;
        state->input_pending = true;
        return;
    }
    commit_input(core, pin, level, input_level(state), t_ns, related_seq);
}

static bool i2c_fault(const tb_core_t *core, uint8_t bus, uint8_t address) {
    return (core->i2c_faults[bus][address / 8u] & (1u << (address % 8u))) != 0u;
}

static void apply_fault(tb_core_t *core, const tb_link_fault_t *fault) {
    if (fault->scope == TB_FAULT_GPIO) {
        tb_pin_t *state = &core->pins[fault->resource];
        uint8_t before = input_level(state);
        uint8_t before_out = output_level(state);
        uint8_t before_trigger = trigger_level(state);
        uint64_t now = core->ports.now_ns(core->ports.context);
        state->fault = fault->kind;
        tb_hcsr04_observe(core, fault->resource, before_trigger, trigger_level(state), now);
        if (fault->kind == TB_FAULT_CLEAR && state->input_pending) {
            state->input_pending = false;
            commit_input(core, fault->resource, state->pending_input, before, now,
                         state->pending_input_seq);
        } else deliver_edge(core, fault->resource, before, now);
        if (before_out != output_level(state)) send_gpio(core, fault->resource, now, TB_CAP_GPIO);
    } else {
        unsigned mask = 1u << (fault->address % 8u);
        uint8_t *entry = &core->i2c_faults[fault->resource][fault->address / 8u];
        *entry = (uint8_t)(fault->kind == TB_FAULT_CLEAR ? (unsigned)*entry & ~mask :
                          (unsigned)*entry | mask);
        if (fault->kind == TB_FAULT_DISCONNECT) {
            for (size_t i = 0; i < TB_I2C_MAX_PENDING; ++i) {
                tb_i2c_slot_t *slot = &core->i2c[i];
                if (slot->occupied && !slot->completed && slot->bus == fault->resource &&
                    slot->address == fault->address) {
                    slot->response = (tb_i2c_response_t){.status = TB_I2C_NAK};
                    slot->completed = true;
                }
            }
        }
    }
}

tb_status_t tb_core_init(tb_core_storage_t *storage, const tb_ports_t *ports, tb_core_t **core) {
    if (storage == NULL || ports == NULL || core == NULL || ports->now_ns == NULL ||
        ports->deliver_event == NULL || ports->link_send == NULL) return TB_EINVAL;
    tb_core_t initial = {.ports = *ports};
    tb_core_t *instance = (tb_core_t *)storage->bytes;
    *instance = initial;
    *core = instance;
    return TB_OK;
}

tb_status_t tb_event_add(tb_core_t *core, uint8_t pin, const tb_event_registration_t *event) {
    if (core == NULL || pin >= TB_GPIO_COUNT || event == NULL ||
        event->edges < TB_EDGE_RISING || event->edges > TB_EDGE_BOTH) return TB_EINVAL;
    if (core->pins[pin].registered) return TB_EBUSY;
    core->pins[pin].event = *event;
    core->pins[pin].registered = true;
    return TB_OK;
}

tb_status_t tb_event_remove(tb_core_t *core, uint8_t pin, uint32_t owner) {
    if (core == NULL || pin >= TB_GPIO_COUNT) return TB_EINVAL;
    tb_pin_t *state = &core->pins[pin];
    if (!state->registered || state->event.owner != owner) return TB_ENOENT;
    state->registered = false;
    return TB_OK;
}

void tb_event_remove_owner(tb_core_t *core, uint32_t owner) {
    if (core == NULL) return;
    for (size_t i = 0; i < TB_GPIO_COUNT; ++i) {
        if (core->pins[i].registered && core->pins[i].event.owner == owner)
            core->pins[i].registered = false;
    }
}

tb_status_t tb_pwm_setup(tb_core_t *core, uint8_t pin, uint16_t range,
                          uint32_t frequency_hz, uint8_t mode) {
    if (core == NULL || pin >= TB_GPIO_COUNT || range != TB_PWM_RANGE || frequency_hz == 0u ||
        (mode != TB_PWM_MODE_MS && mode != TB_PWM_MODE_BALANCED)) return TB_EINVAL;
    core->pins[pin].pwm = (tb_pwm_t){pin, range, 0, frequency_hz, mode};
    core->pins[pin].pwm_configured = true;
    send_pwm(core, pin, core->ports.now_ns(core->ports.context), TB_CAP_PWM);
    return TB_OK;
}

tb_status_t tb_pwm_duty(tb_core_t *core, uint8_t pin, uint16_t duty) {
    if (core == NULL || pin >= TB_GPIO_COUNT || duty > TB_PWM_RANGE) return TB_EINVAL;
    if (!core->pins[pin].pwm_configured) return TB_ENOENT;
    core->pins[pin].pwm.duty = duty;
    send_pwm(core, pin, core->ports.now_ns(core->ports.context), TB_CAP_PWM);
    return TB_OK;
}

tb_status_t tb_gpio_execute(tb_core_t *core, const tb_gpio_command_t *command,
                            tb_gpio_result_t *result) {
    if (core == NULL || command == NULL || result == NULL || command->pin >= TB_GPIO_COUNT)
        return TB_EINVAL;
    uint8_t pin = command->pin;
    tb_pin_t *state = &core->pins[pin];
    tb_gpio_result_t output = {0};
    tb_status_t status = TB_OK;
    switch (command->kind) {
    case TB_GPIO_SET_SELECT:
        if (command->argument.select > TB_SELECT_ALT5) return TB_EINVAL;
        output.value = state->select;
        if (state->select != command->argument.select) {
            uint8_t before = trigger_level(state);
            uint64_t now = core->ports.now_ns(core->ports.context);
            state->select = command->argument.select;
            tb_hcsr04_observe(core, pin, before, trigger_level(state), now);
            send_gpio(core, pin, now, TB_CAP_GPIO);
        }
        break;
    case TB_GPIO_GET_SELECT:
        output.value = state->select;
        break;
    case TB_GPIO_WRITE:
        if (command->argument.level > 1u) return TB_EINVAL;
        if (state->latch != command->argument.level || state->fault != TB_FAULT_CLEAR) {
            uint8_t before = trigger_level(state);
            uint64_t now = core->ports.now_ns(core->ports.context);
            state->latch = command->argument.level;
            tb_hcsr04_observe(core, pin, before, trigger_level(state), now);
            send_gpio(core, pin, now, TB_CAP_GPIO);
        }
        break;
    case TB_GPIO_READ:
        output.value = state->select == TB_SELECT_INPUT ? input_level(state) :
                       state->fault == TB_FAULT_DISCONNECT ? state->latch : output_level(state);
        break;
    case TB_GPIO_PUD:
        if (command->argument.pull > TB_PULL_UP) return TB_EINVAL;
        if (state->pull != command->argument.pull) {
            uint8_t before = input_level(state);
            uint64_t t_ns = core->ports.now_ns(core->ports.context);
            state->pull = command->argument.pull;
            send_gpio(core, pin, t_ns, TB_CAP_GPIO);
            if (state->select == TB_SELECT_INPUT &&
                (!state->driven || state->fault == TB_FAULT_DISCONNECT)) {
                deliver_edge(core, pin, before, t_ns);
                send_input_notice(core, pin, t_ns, 0);
            }
        }
        break;
    case TB_GPIO_ADD_EVENT:
        status = tb_event_add(core, pin, &command->argument.event);
        break;
    case TB_GPIO_PWM_SETUP:
        status = tb_pwm_setup(core, pin, command->argument.pwm_setup.range,
                              command->argument.pwm_setup.frequency_hz,
                              command->argument.pwm_setup.mode);
        break;
    case TB_GPIO_PWM_DUTY:
        status = tb_pwm_duty(core, pin, command->argument.duty);
        break;
    default:
        return TB_EINVAL;
    }
    if (status == TB_OK) *result = output;
    return status;
}

tb_status_t tb_gpio_input(tb_core_t *core, uint8_t pin, uint8_t level, uint64_t t_ns) {
    if (core == NULL || pin >= TB_GPIO_COUNT || level > TB_INPUT_RELEASE) return TB_EINVAL;
    apply_input(core, pin, level, t_ns, 0);
    return TB_OK;
}

tb_status_t tb_link_receive(tb_core_t *core, const tb_link_frame_t *frame) {
    if (core == NULL || frame == NULL) return TB_EINVAL;
    uint8_t bytes[TB_LINK_MAX_FRAME];
    size_t written = 0;
    if (tb_link_encode(frame, bytes, sizeof(bytes), &written) != TB_LINK_OK) return TB_EPROTO;
    if (frame->type == TB_LINK_HELLO) {
        if (core->connected || frame->payload.hello.role != TB_ROLE_HOST) return TB_EPROTO;
        core->capabilities = frame->payload.hello.capabilities & TARGET_CAPABILITIES;
        core->connected = true;
        tb_link_frame_t reply = {.type = TB_LINK_HELLO};
        reply.payload.hello = (tb_link_hello_t){TB_ROLE_TARGET, TB_GPIO_COUNT, TB_PWM_RANGE,
                                               TARGET_CAPABILITIES};
        send_frame(core, &reply, core->ports.now_ns(core->ports.context), 0);
        for (uint8_t i = 0; i < TB_GPIO_COUNT; ++i)
            send_gpio(core, i, core->ports.now_ns(core->ports.context), 0);
        for (uint8_t i = 0; i < TB_GPIO_COUNT; ++i) {
            if (core->pins[i].pwm_configured)
                send_pwm(core, i, core->ports.now_ns(core->ports.context), 0);
        }
        return TB_OK;
    }
    if (!core->connected) return TB_EPROTO;
    switch (frame->type) {
    case TB_LINK_GPIO_IN:
        if ((core->capabilities & TB_CAP_GPIO) == 0u) return TB_EPROTO;
        if (frame->payload.gpio_in.pin >= TB_GPIO_COUNT) return TB_EPROTO;
        apply_input(core, frame->payload.gpio_in.pin, frame->payload.gpio_in.level,
                    core->ports.now_ns(core->ports.context), frame->seq);
        return TB_OK;
    case TB_LINK_I2C_XFER_RESP:
        if ((core->capabilities & TB_CAP_I2C) == 0u) return TB_EPROTO;
        return tb_i2c_complete(core, frame->seq, &frame->payload.i2c_resp);
    case TB_LINK_TIME_SYNC: {
        if (frame->payload.time_sync.mode != TB_SYNC_REQUEST) return TB_EPROTO;
        tb_link_frame_t reply = {.type = TB_LINK_TIME_SYNC, .seq = frame->seq};
        reply.payload.time_sync = (tb_link_time_sync_t){TB_SYNC_RESPONSE,
                                                       frame->payload.time_sync.host_ns};
        send_frame(core, &reply, core->ports.now_ns(core->ports.context), 0);
        return TB_OK;
    }
    case TB_LINK_PHYS:
        if ((core->capabilities & TB_CAP_PHYS) == 0u) return TB_EPROTO;
        return tb_hcsr04_receive(core, frame);
    case TB_LINK_FAULT:
        if ((core->capabilities & TB_CAP_FAULT) == 0u) return TB_EPROTO;
        apply_fault(core, &frame->payload.fault);
        return TB_OK;
    default:
        return TB_EPROTO;
    }
}

void tb_link_session_reset(tb_core_t *core) {
    if (core == NULL) return;
    core->connected = false;
    core->capabilities = 0;
    tb_hcsr04_reset(core);
    for (size_t bus = 0; bus < 256u; ++bus) {
        for (size_t entry = 0; entry < 16u; ++entry) core->i2c_faults[bus][entry] = 0;
    }
    for (size_t i = 0; i < TB_I2C_MAX_PENDING; ++i) {
        tb_i2c_slot_t *slot = &core->i2c[i];
        if (slot->occupied && !slot->completed) {
            slot->response = (tb_i2c_response_t){.status = TB_I2C_TIMEOUT};
            slot->completed = true;
        }
    }
    uint64_t t_ns = core->ports.now_ns(core->ports.context);
    for (uint8_t i = 0; i < TB_GPIO_COUNT; ++i) {
        tb_pin_t *state = &core->pins[i];
        uint8_t before = input_level(state);
        state->fault = TB_FAULT_CLEAR;
        state->input_pending = false;
        state->driven = false;
        deliver_edge(core, i, before, t_ns);
    }
}

uint32_t tb_link_dropped(const tb_core_t *core) {
    return core == NULL ? 0 : core->dropped;
}

static tb_i2c_slot_t *i2c_find(tb_core_t *core, uint32_t seq) {
    for (size_t i = 0; i < TB_I2C_MAX_PENDING; ++i) {
        if (core->i2c[i].occupied && core->i2c[i].seq == seq) return &core->i2c[i];
    }
    return NULL;
}

static void i2c_timeout(tb_core_t *core, tb_i2c_slot_t *slot, uint64_t now) {
    slot->response = (tb_i2c_response_t){.status = TB_I2C_TIMEOUT};
    slot->completed = true;
    tb_link_frame_t notice = {.type = TB_LINK_NOTICE};
    notice.payload.notice = (tb_link_notice_t){TB_NOTICE_I2C_TIMEOUT, TB_NOTICE_NO_PIN, 0, slot->seq};
    (void)send_frame(core, &notice, now, TB_CAP_I2C);
}

tb_status_t tb_i2c_begin(tb_core_t *core, const tb_i2c_request_t *request,
                        uint64_t deadline_ns, uint32_t *seq) {
    if (core == NULL || request == NULL || seq == NULL) return TB_EINVAL;
    tb_link_frame_t frame = {.version = TB_LINK_VERSION, .type = TB_LINK_I2C_XFER_REQ};
    frame.payload.i2c_req = *request;
    uint8_t bytes[TB_LINK_MAX_FRAME];
    size_t written = 0;
    if (tb_link_encode(&frame, bytes, sizeof(bytes), &written) != TB_LINK_OK) return TB_EINVAL;
    uint64_t now = core->ports.now_ns(core->ports.context);
    if (deadline_ns <= now) return TB_EINVAL;
    if (i2c_find(core, core->next_seq) != NULL) return TB_EBUSY;
    tb_i2c_slot_t *free_slot = NULL;
    for (size_t i = 0; i < TB_I2C_MAX_PENDING; ++i) {
        if (!core->i2c[i].occupied) { free_slot = &core->i2c[i]; break; }
    }
    if (free_slot == NULL) return TB_ENOSPC;
    bool local_nak = core->connected && (core->capabilities & TB_CAP_I2C) != 0u &&
                     i2c_fault(core, request->bus, request->address) != 0u;
    /* A local completion must not introduce a gap in the counted wire sequence. */
    if (local_nak) {
        frame.seq = core->next_seq - 1u;
        while (i2c_find(core, frame.seq) != NULL) --frame.seq;
    }
    else if (send_frame(core, &frame, now, TB_CAP_I2C) != TB_OK) return TB_EIO;
    *free_slot = (tb_i2c_slot_t){.deadline_ns = deadline_ns, .seq = frame.seq,
                                .read_len = request->read_len, .bus = request->bus,
                                .address = request->address, .occupied = true,
                                .completed = local_nak,
                                .response = {.status = local_nak ? TB_I2C_NAK : TB_I2C_OK}};
    *seq = frame.seq;
    return TB_OK;
}

tb_status_t tb_i2c_complete(tb_core_t *core, uint32_t seq, const tb_i2c_response_t *response) {
    if (core == NULL || response == NULL) return TB_EINVAL;
    tb_i2c_slot_t *slot = i2c_find(core, seq);
    if (slot == NULL || slot->completed) return TB_ENOENT;
    tb_link_frame_t frame = {.version = TB_LINK_VERSION, .type = TB_LINK_I2C_XFER_RESP};
    frame.payload.i2c_resp = *response;
    uint8_t bytes[TB_LINK_MAX_FRAME];
    size_t written = 0;
    if (tb_link_encode(&frame, bytes, sizeof(bytes), &written) != TB_LINK_OK ||
        (response->status == TB_I2C_OK && response->read_len != slot->read_len)) return TB_EPROTO;
    uint64_t now = core->ports.now_ns(core->ports.context);
    if (now >= slot->deadline_ns) i2c_timeout(core, slot, now);
    else {
        slot->response = *response;
        slot->completed = true;
    }
    return TB_OK;
}

void tb_i2c_expire(tb_core_t *core) {
    if (core == NULL) return;
    uint64_t now = core->ports.now_ns(core->ports.context);
    for (size_t i = 0; i < TB_I2C_MAX_PENDING; ++i) {
        tb_i2c_slot_t *slot = &core->i2c[i];
        if (slot->occupied && !slot->completed && now >= slot->deadline_ns)
            i2c_timeout(core, slot, now);
    }
}

tb_status_t tb_i2c_cancel(tb_core_t *core, uint32_t seq) {
    if (core == NULL) return TB_EINVAL;
    tb_i2c_slot_t *slot = i2c_find(core, seq);
    if (slot == NULL) return TB_ENOENT;
    slot->occupied = false;
    return TB_OK;
}

tb_status_t tb_i2c_next_deadline(const tb_core_t *core, uint64_t *deadline_ns) {
    if (core == NULL || deadline_ns == NULL) return TB_EINVAL;
    bool found = false;
    uint64_t earliest = UINT64_MAX;
    for (size_t i = 0; i < TB_I2C_MAX_PENDING; ++i) {
        const tb_i2c_slot_t *slot = &core->i2c[i];
        if (slot->occupied && !slot->completed) {
            found = true;
            if (slot->deadline_ns < earliest) earliest = slot->deadline_ns;
        }
    }
    if (!found) return TB_ENOENT;
    *deadline_ns = earliest;
    return TB_OK;
}

tb_status_t tb_i2c_take(tb_core_t *core, uint32_t seq, tb_i2c_response_t *response) {
    if (core == NULL || response == NULL) return TB_EINVAL;
    tb_i2c_slot_t *slot = i2c_find(core, seq);
    if (slot == NULL) return TB_ENOENT;
    if (!slot->completed) return TB_EAGAIN;
    *response = slot->response;
    slot->occupied = false;
    return TB_OK;
}
