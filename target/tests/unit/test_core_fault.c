#include "tb_core_fake.h"
#include "../../core/src/tb_core_internal.h"

static void setup(tb_fake_t *fake) {
    fake_init(fake);
    fake_connect(fake, TB_CAP_ALL);
    fake->frame_count = 0;
}

static tb_link_frame_t fault_frame(uint8_t scope, uint8_t resource, uint8_t address, uint8_t kind) {
    tb_link_frame_t frame = {.version = TB_LINK_VERSION, .type = TB_LINK_FAULT,
                            .seq = 500, .t_ns = UINT64_MAX};
    frame.payload.fault = (tb_link_fault_t){scope, resource, address, kind};
    return frame;
}

static void fault(tb_fake_t *fake, uint8_t scope, uint8_t resource, uint8_t address, uint8_t kind) {
    tb_link_frame_t frame = fault_frame(scope, resource, address, kind);
    TB_CHECK_EQ_U(tb_link_receive(fake->core, &frame), TB_OK);
}

static void gpio_fault(tb_fake_t *fake, uint8_t kind) { fault(fake, TB_FAULT_GPIO, 20, 0, kind); }
static uint32_t read_pin(tb_fake_t *fake, uint8_t pin) { return gpio_u8(fake, TB_GPIO_READ, pin, 0); }

static uint32_t begin(tb_fake_t *fake, uint8_t bus, uint8_t address) {
    tb_i2c_request_t request = {.bus = bus, .address = address, .stop = 1, .read_len = 2};
    uint32_t seq = UINT32_MAX;
    TB_CHECK_EQ_U(tb_i2c_begin(fake->core, &request, fake->now + 100, &seq), TB_OK);
    return seq;
}

static void take(tb_fake_t *fake, uint32_t seq, uint8_t status) {
    tb_i2c_response_t response = {.status = 255};
    TB_CHECK_EQ_U(tb_i2c_take(fake->core, seq, &response), TB_OK);
    TB_CHECK_EQ_U(response.status, status);
    TB_CHECK_EQ_U(response.read_len, status == TB_I2C_OK ? 2 : 0);
}

static void register_edges(tb_fake_t *fake) {
    tb_event_registration_t registration = {7, 99, TB_EDGE_BOTH};
    TB_CHECK_EQ_U(tb_event_add(fake->core, 20, &registration), TB_OK);
}

static void negotiation(void) {
    tb_fake_t fake;
    fake_init(&fake);
    tb_link_frame_t frame = fault_frame(TB_FAULT_GPIO, 20, 0, TB_FAULT_STUCK_HIGH);
    TB_CHECK_EQ_U(tb_link_receive(fake.core, &frame), TB_EPROTO);
    fake_connect(&fake, TB_CAP_GPIO | TB_CAP_PWM | TB_CAP_I2C);
    TB_CHECK_EQ_U(fake.frames[0].payload.hello.capabilities,
                  TB_CAP_GPIO | TB_CAP_PWM | TB_CAP_I2C | TB_CAP_PHYS | TB_CAP_FAULT);
    TB_CHECK_EQ_U(tb_link_receive(fake.core, &frame), TB_EPROTO);
    TB_CHECK_EQ_U(read_pin(&fake, 20), 0);
    tb_link_session_reset(fake.core);
    fake.frame_count = 0;
    fake_connect(&fake, TB_CAP_FAULT);
    TB_CHECK_EQ_U(tb_link_receive(fake.core, &frame), TB_OK);
    TB_CHECK_EQ_U(read_pin(&fake, 20), 1);
    fault(&fake, TB_FAULT_I2C, 1, 68, TB_FAULT_NAK);
    tb_i2c_request_t request = {.bus = 1, .address = 68, .read_len = 1};
    uint32_t seq = UINT32_MAX;
    TB_CHECK_EQ_U(tb_i2c_begin(fake.core, &request, fake.now + 1, &seq), TB_EIO);
    TB_CHECK_EQ_U(seq, UINT32_MAX);
    TB_CHECK_EQ_U(tb_core_version(), 3);
}

static void receipt_order(void) {
    tb_fake_t fake;
    setup(&fake);
    register_edges(&fake);
    gpio_fault(&fake, TB_FAULT_STUCK_HIGH);
    TB_CHECK_EQ_U(read_pin(&fake, 20), 1);
    TB_CHECK_EQ_U(fake.events[0].t_ns, fake.now);
    TB_CHECK_EQ_U(fake.frames[0].t_ns, fake.now);
    tb_link_frame_t frame = fault_frame(TB_FAULT_GPIO, 20, 0, TB_FAULT_STUCK_LOW);
    frame.t_ns = 0;
    ++fake.now;
    TB_CHECK_EQ_U(tb_link_receive(fake.core, &frame), TB_OK);
    TB_CHECK_EQ_U(read_pin(&fake, 20), 0);
    TB_CHECK_EQ_U(fake.events[1].t_ns, fake.now);
    TB_CHECK_EQ_U(fake.frames[1].t_ns, fake.now);
    frame = (tb_link_frame_t){.version = TB_LINK_VERSION, .type = TB_LINK_TIME_SYNC,
                             .seq = 777, .payload.time_sync = {TB_SYNC_REQUEST, 10}};
    TB_CHECK_EQ_U(tb_link_receive(fake.core, &frame), TB_OK);
    TB_CHECK_EQ_U(fake.frames[2].type, TB_LINK_TIME_SYNC);
    TB_CHECK(fake.frames[1].t_ns <= fake.frames[2].t_ns);
}

static void stuck_reads(void) {
    tb_fake_t fake;
    setup(&fake);
    for (uint8_t select = TB_SELECT_INPUT; select <= TB_SELECT_ALT5; ++select) {
        (void)gpio_u8(&fake, TB_GPIO_SET_SELECT, 20, select);
        (void)gpio_u8(&fake, TB_GPIO_WRITE, 20, 1);
        gpio_fault(&fake, TB_FAULT_STUCK_LOW);
        TB_CHECK_EQ_U(read_pin(&fake, 20), 0);
        (void)gpio_u8(&fake, TB_GPIO_WRITE, 20, 0);
        gpio_fault(&fake, TB_FAULT_STUCK_HIGH);
        TB_CHECK_EQ_U(read_pin(&fake, 20), 1);
    }
}

static void stuck_edges(void) {
    tb_fake_t fake;
    setup(&fake);
    register_edges(&fake);
    gpio_fault(&fake, TB_FAULT_STUCK_HIGH);
    TB_CHECK_EQ_U(fake.event_count, 1);
    TB_CHECK_EQ_U(fake.events[0].edge, TB_EDGE_RISING);
    gpio_fault(&fake, TB_FAULT_STUCK_HIGH);
    TB_CHECK_EQ_U(fake.event_count, 1);
    gpio_fault(&fake, TB_FAULT_CLEAR);
    TB_CHECK_EQ_U(fake.event_count, 2);
    TB_CHECK_EQ_U(fake.events[1].edge, TB_EDGE_FALLING);
    TB_CHECK_EQ_U(tb_gpio_input(fake.core, 20, TB_INPUT_HIGH, fake.now), TB_OK);
    gpio_fault(&fake, TB_FAULT_STUCK_LOW);
    TB_CHECK_EQ_U(fake.event_count, 4);
    TB_CHECK_EQ_U(fake.events[3].edge, TB_EDGE_FALLING);
    gpio_fault(&fake, TB_FAULT_CLEAR);
    TB_CHECK_EQ_U(fake.event_count, 5);
    TB_CHECK_EQ_U(fake.events[4].edge, TB_EDGE_RISING);
    TB_CHECK_EQ_U(fake.events[4].owner, 7);
    TB_CHECK_EQ_U(fake.events[4].token, 99);
}

static void stuck_latch(void) {
    tb_fake_t fake;
    setup(&fake);
    (void)gpio_u8(&fake, TB_GPIO_SET_SELECT, 20, TB_SELECT_OUTPUT);
    gpio_fault(&fake, TB_FAULT_STUCK_LOW);
    fake.frame_count = 0;
    (void)gpio_u8(&fake, TB_GPIO_WRITE, 20, 1);
    TB_CHECK_EQ_U(read_pin(&fake, 20), 0);
    expect_gpio(&fake.frames[0], 20, 0, TB_SELECT_OUTPUT, TB_PULL_OFF, fake.now);
    gpio_fault(&fake, TB_FAULT_CLEAR);
    TB_CHECK_EQ_U(read_pin(&fake, 20), 1);
    expect_gpio(&fake.frames[1], 20, 1, TB_SELECT_OUTPUT, TB_PULL_OFF, fake.now);
    gpio_fault(&fake, TB_FAULT_STUCK_HIGH);
    (void)gpio_u8(&fake, TB_GPIO_WRITE, 20, 0);
    expect_gpio(&fake.frames[2], 20, 1, TB_SELECT_OUTPUT, TB_PULL_OFF, fake.now);
    gpio_fault(&fake, TB_FAULT_CLEAR);
    TB_CHECK_EQ_U(read_pin(&fake, 20), 0);
    expect_gpio(&fake.frames[3], 20, 0, TB_SELECT_OUTPUT, TB_PULL_OFF, fake.now);
    TB_CHECK_EQ_U(fake.frame_count, 4);
}

static void stuck_input(void) {
    tb_fake_t fake;
    setup(&fake);
    register_edges(&fake);
    gpio_fault(&fake, TB_FAULT_STUCK_LOW);
    tb_link_frame_t frame = host_input(20, TB_INPUT_HIGH, 42, 0);
    TB_CHECK_EQ_U(tb_link_receive(fake.core, &frame), TB_OK);
    TB_CHECK_EQ_U(fake.event_count, 0);
    TB_CHECK_EQ_U(fake.frame_count, 0);
    ++fake.now;
    gpio_fault(&fake, TB_FAULT_CLEAR);
    expect_notice(&fake.frames[0], 20, 1, fake.now, 42);
    TB_CHECK_EQ_U(read_pin(&fake, 20), 1);
    TB_CHECK_EQ_U(fake.event_count, 1);
    TB_CHECK_EQ_U(fake.events[0].edge, TB_EDGE_RISING);
    gpio_fault(&fake, TB_FAULT_STUCK_HIGH);
    (void)gpio_u8(&fake, TB_GPIO_PUD, 20, TB_PULL_UP);
    TB_CHECK_EQ_U(tb_gpio_input(fake.core, 20, TB_INPUT_RELEASE, fake.now), TB_OK);
    TB_CHECK_EQ_U(fake.frame_count, 3);
    gpio_fault(&fake, TB_FAULT_CLEAR);
    expect_notice(&fake.frames[3], 20, 1, fake.now, 0);
    TB_CHECK_EQ_U(read_pin(&fake, 20), 1);
    TB_CHECK_EQ_U(fake.event_count, 1);
}

static void disconnect_input(void) {
    tb_fake_t fake;
    setup(&fake);
    (void)gpio_u8(&fake, TB_GPIO_PUD, 20, TB_PULL_UP);
    TB_CHECK_EQ_U(tb_gpio_input(fake.core, 20, TB_INPUT_LOW, fake.now), TB_OK);
    register_edges(&fake);
    gpio_fault(&fake, TB_FAULT_DISCONNECT);
    TB_CHECK_EQ_U(read_pin(&fake, 20), 1);
    TB_CHECK_EQ_U(fake.event_count, 1);
    fake.frame_count = 0;
    tb_link_frame_t frame = host_input(20, TB_INPUT_RELEASE, 40, 0);
    TB_CHECK_EQ_U(tb_link_receive(fake.core, &frame), TB_OK);
    TB_CHECK_EQ_U(fake.frame_count, 0);
    TB_CHECK_EQ_U(fake.event_count, 1);
    ++fake.now;
    gpio_fault(&fake, TB_FAULT_CLEAR);
    TB_CHECK_EQ_U(read_pin(&fake, 20), 1);
    TB_CHECK_EQ_U(fake.event_count, 1);
    expect_notice(&fake.frames[0], 20, 1, fake.now, 40);
    TB_CHECK_EQ_U(tb_gpio_input(fake.core, 20, TB_INPUT_LOW, fake.now), TB_OK);
    TB_CHECK_EQ_U(read_pin(&fake, 20), 0);
    TB_CHECK_EQ_U(fake.event_count, 2);
}

static void pending_setup(tb_fake_t *fake, uint8_t kind, uint8_t pull, uint8_t level) {
    setup(fake);
    (void)gpio_u8(fake, TB_GPIO_PUD, 20, pull);
    TB_CHECK_EQ_U(tb_gpio_input(fake->core, 20, level, fake->now), TB_OK);
    register_edges(fake);
    gpio_fault(fake, kind);
    fake->event_count = 0;
    fake->frame_count = 0;
}

static void pending_frame(tb_fake_t *fake, uint8_t level, uint32_t seq, uint64_t t_ns) {
    tb_link_frame_t frame = host_input(20, level, seq, t_ns);
    TB_CHECK_EQ_U(tb_link_receive(fake->core, &frame), TB_OK);
    TB_CHECK_EQ_U(fake->event_count, 0);
    TB_CHECK_EQ_U(fake->frame_count, 0);
}

static void pending_release(uint8_t kind) {
    tb_fake_t fake;
    pending_setup(&fake, kind, TB_PULL_UP, TB_INPUT_LOW);
    pending_frame(&fake, TB_INPUT_RELEASE, 42, 0);
    fake.now += 100;
    gpio_fault(&fake, TB_FAULT_CLEAR);
    TB_CHECK_EQ_U(read_pin(&fake, 20), 1);
    TB_CHECK_EQ_U(fake.event_count, kind == TB_FAULT_STUCK_LOW ? 1 : 0);
    if (fake.event_count != 0u) TB_CHECK_EQ_U(fake.events[0].edge, TB_EDGE_RISING);
    expect_notice(&fake.frames[0], 20, 1, fake.now, 42);
}

static void pending_last(uint8_t kind) {
    tb_fake_t fake;
    pending_setup(&fake, kind, TB_PULL_UP, TB_INPUT_LOW);
    pending_frame(&fake, TB_INPUT_HIGH, 500, 100);
    pending_frame(&fake, TB_INPUT_LOW, 200, 999);
    pending_frame(&fake, TB_INPUT_RELEASE, 100, 1);
    ++fake.now;
    gpio_fault(&fake, TB_FAULT_CLEAR);
    TB_CHECK_EQ_U(read_pin(&fake, 20), 1);
    expect_notice(&fake.frames[0], 20, 1, fake.now, 100);
    TB_CHECK_EQ_U(fake.frame_count, kind == TB_FAULT_STUCK_HIGH ? 2 : 1);
    TB_CHECK_EQ_U(fake.event_count, kind == TB_FAULT_STUCK_LOW ? 1 : 0);
    size_t frames = fake.frame_count;
    gpio_fault(&fake, TB_FAULT_CLEAR);
    TB_CHECK_EQ_U(fake.frame_count, frames);
}

static void pending_notice(uint8_t kind) {
    tb_fake_t fake;
    pending_setup(&fake, kind, TB_PULL_OFF, TB_INPUT_LOW);
    pending_frame(&fake, TB_INPUT_HIGH, UINT32_MAX, 1);
    fake.now = 98765;
    gpio_fault(&fake, TB_FAULT_CLEAR);
    TB_CHECK_EQ_U(read_pin(&fake, 20), 1);
    expect_notice(&fake.frames[0], 20, 1, fake.now, UINT32_MAX);
    TB_CHECK_EQ_U(fake.event_count, kind == TB_FAULT_STUCK_HIGH ? 0 : 1);
    if (fake.event_count != 0u) {
        TB_CHECK_EQ_U(fake.events[0].edge, TB_EDGE_RISING);
        TB_CHECK_EQ_U(fake.events[0].t_ns, fake.now);
    }
}

static void pending_replace(uint8_t kind) {
    tb_fake_t fake;
    pending_setup(&fake, kind, TB_PULL_UP, TB_INPUT_LOW);
    pending_frame(&fake, TB_INPUT_RELEASE, 70, 1);
    gpio_fault(&fake, kind == TB_FAULT_DISCONNECT ? TB_FAULT_STUCK_HIGH : TB_FAULT_DISCONNECT);
    gpio_fault(&fake, TB_FAULT_STUCK_LOW);
    fake.frame_count = 0;
    fake.event_count = 0;
    fake.now += 30;
    gpio_fault(&fake, TB_FAULT_CLEAR);
    TB_CHECK_EQ_U(read_pin(&fake, 20), 1);
    TB_CHECK_EQ_U(fake.event_count, 1);
    expect_notice(&fake.frames[0], 20, 1, fake.now, 70);
    TB_CHECK_EQ_U(fake.frame_count, 1);
}

static void pending_reset(uint8_t kind) {
    tb_fake_t fake;
    pending_setup(&fake, kind, TB_PULL_UP, TB_INPUT_HIGH);
    pending_frame(&fake, TB_INPUT_LOW, 71, 1);
    tb_link_session_reset(fake.core);
    TB_CHECK_EQ_U(fake.frame_count, 0);
    TB_CHECK_EQ_U(read_pin(&fake, 20), 1);
    fake_connect(&fake, TB_CAP_ALL);
    fake.frame_count = 0;
    fake.event_count = 0;
    gpio_fault(&fake, TB_FAULT_CLEAR);
    TB_CHECK_EQ_U(fake.frame_count, 0);
    TB_CHECK_EQ_U(fake.event_count, 0);
    TB_CHECK_EQ_U(read_pin(&fake, 20), 1);
    gpio_fault(&fake, kind);
    fake.frame_count = 0;
    gpio_fault(&fake, TB_FAULT_CLEAR);
    for (size_t i = 0; i < fake.frame_count; ++i)
        TB_CHECK_EQ_U(fake.frames[i].type, TB_LINK_GPIO_OUT);
    TB_CHECK_EQ_U(read_pin(&fake, 20), 1);
}

static void pending_direct(uint8_t kind) {
    tb_fake_t fake;
    pending_setup(&fake, kind, TB_PULL_OFF, TB_INPUT_LOW);
    TB_CHECK_EQ_U(tb_gpio_input(fake.core, 20, TB_INPUT_HIGH, UINT64_MAX), TB_OK);
    TB_CHECK_EQ_U(fake.frame_count, 0);
    TB_CHECK_EQ_U(fake.event_count, 0);
    fake.now += 50;
    gpio_fault(&fake, TB_FAULT_CLEAR);
    expect_notice(&fake.frames[0], 20, 1, fake.now, 0);
    TB_CHECK_EQ_U(read_pin(&fake, 20), 1);
}

static void fault_pull_notice(void) {
    const uint8_t kinds[] = {TB_FAULT_STUCK_LOW, TB_FAULT_STUCK_HIGH, TB_FAULT_DISCONNECT};
    for (size_t i = 0; i < sizeof(kinds); ++i) {
        tb_fake_t fake;
        pending_setup(&fake, kinds[i], TB_PULL_OFF, TB_INPUT_RELEASE);
        (void)gpio_u8(&fake, TB_GPIO_PUD, 20, TB_PULL_UP);
        (void)gpio_u8(&fake, TB_GPIO_PUD, 20, TB_PULL_DOWN);
        TB_CHECK_EQ_U(fake.frame_count, 2);
        for (size_t j = 0; j < fake.frame_count; ++j)
            TB_CHECK_EQ_U(fake.frames[j].type, TB_LINK_GPIO_OUT);
        TB_CHECK_EQ_U(fake.event_count, kinds[i] == TB_FAULT_DISCONNECT ? 2 : 0);
    }
}

static void fault_write_observations(void) {
    const uint8_t kinds[] = {TB_FAULT_STUCK_LOW, TB_FAULT_STUCK_HIGH, TB_FAULT_DISCONNECT};
    for (size_t i = 0; i < sizeof(kinds); ++i) {
        tb_fake_t fake;
        setup(&fake);
        (void)gpio_u8(&fake, TB_GPIO_SET_SELECT, 20, TB_SELECT_OUTPUT);
        gpio_fault(&fake, kinds[i]);
        fake.frame_count = 0;
        for (size_t j = 0; j < 3u; ++j) (void)gpio_u8(&fake, TB_GPIO_WRITE, 20, 0);
        for (size_t j = 0; j < 2u; ++j) (void)gpio_u8(&fake, TB_GPIO_WRITE, 20, 1);
        TB_CHECK_EQ_U(fake.frame_count, 5);
        for (size_t j = 0; j < fake.frame_count; ++j)
            expect_gpio(&fake.frames[j], 20, (uint8_t)(kinds[i] == TB_FAULT_STUCK_HIGH),
                        TB_SELECT_OUTPUT, TB_PULL_OFF, fake.now);
        gpio_fault(&fake, TB_FAULT_CLEAR);
        size_t frames = fake.frame_count;
        (void)gpio_u8(&fake, TB_GPIO_WRITE, 20, 1);
        TB_CHECK_EQ_U(fake.frame_count, frames);
    }
}

static void disconnect_output(void) {
    tb_fake_t fake;
    setup(&fake);
    (void)gpio_u8(&fake, TB_GPIO_SET_SELECT, 20, TB_SELECT_OUTPUT);
    (void)gpio_u8(&fake, TB_GPIO_WRITE, 20, 1);
    fake.frame_count = 0;
    gpio_fault(&fake, TB_FAULT_DISCONNECT);
    expect_gpio(&fake.frames[0], 20, 0, TB_SELECT_OUTPUT, TB_PULL_OFF, fake.now);
    TB_CHECK_EQ_U(read_pin(&fake, 20), 1);
    (void)gpio_u8(&fake, TB_GPIO_WRITE, 20, 0);
    (void)gpio_u8(&fake, TB_GPIO_WRITE, 20, 1);
    expect_gpio(&fake.frames[2], 20, 0, TB_SELECT_OUTPUT, TB_PULL_OFF, fake.now);
    gpio_fault(&fake, TB_FAULT_CLEAR);
    expect_gpio(&fake.frames[3], 20, 1, TB_SELECT_OUTPUT, TB_PULL_OFF, fake.now);
}

static void gpio_replacement(void) {
    tb_fake_t fake;
    setup(&fake);
    register_edges(&fake);
    gpio_fault(&fake, TB_FAULT_STUCK_HIGH);
    gpio_fault(&fake, TB_FAULT_DISCONNECT);
    TB_CHECK_EQ_U(read_pin(&fake, 20), 0);
    gpio_fault(&fake, TB_FAULT_STUCK_LOW);
    TB_CHECK_EQ_U(tb_gpio_input(fake.core, 20, TB_INPUT_HIGH, fake.now), TB_OK);
    gpio_fault(&fake, TB_FAULT_CLEAR);
    TB_CHECK_EQ_U(read_pin(&fake, 20), 1);
    TB_CHECK_EQ_U(fake.event_count, 3);
}

static void clear_no_fault(void) {
    tb_fake_t fake;
    setup(&fake);
    register_edges(&fake);
    gpio_fault(&fake, TB_FAULT_CLEAR);
    gpio_fault(&fake, TB_FAULT_CLEAR);
    fault(&fake, TB_FAULT_I2C, 255, 127, TB_FAULT_CLEAR);
    TB_CHECK_EQ_U(fake.frame_count, 0);
    TB_CHECK_EQ_U(fake.event_count, 0);
    uint32_t seq = begin(&fake, 255, 127);
    TB_CHECK_EQ_U(fake.frames[0].type, TB_LINK_I2C_XFER_REQ);
    TB_CHECK_EQ_U(tb_i2c_cancel(fake.core, seq), TB_OK);
}

static void gpio_isolation(void) {
    tb_fake_t fake;
    setup(&fake);
    TB_CHECK_EQ_U(tb_gpio_input(fake.core, 21, TB_INPUT_HIGH, fake.now), TB_OK);
    fake.frame_count = 0;
    gpio_fault(&fake, TB_FAULT_STUCK_LOW);
    TB_CHECK_EQ_U(read_pin(&fake, 21), 1);
    gpio_fault(&fake, TB_FAULT_DISCONNECT);
    TB_CHECK_EQ_U(tb_gpio_input(fake.core, 21, TB_INPUT_LOW, fake.now), TB_OK);
    TB_CHECK_EQ_U(read_pin(&fake, 21), 0);
    expect_notice(&fake.frames[0], 21, 0, fake.now, 0);
}

static void pwm_fault(void) {
    tb_fake_t fake;
    setup(&fake);
    (void)gpio_u8(&fake, TB_GPIO_SET_SELECT, 20, TB_SELECT_ALT5);
    TB_CHECK_EQ_U(tb_pwm_setup(fake.core, 20, TB_PWM_RANGE, 50, TB_PWM_MODE_MS), TB_OK);
    gpio_fault(&fake, TB_FAULT_STUCK_HIGH);
    fake.frame_count = 0;
    TB_CHECK_EQ_U(tb_pwm_duty(fake.core, 20, 123), TB_OK);
    expect_pwm(&fake.frames[0], 20, 123, 50, TB_PWM_MODE_MS, fake.now);
    TB_CHECK_EQ_U(read_pin(&fake, 20), 1);
    gpio_fault(&fake, TB_FAULT_CLEAR);
    TB_CHECK_EQ_U(read_pin(&fake, 20), 0);
    TB_CHECK_EQ_U(fake.core->pins[20].pwm.duty, 123);
    TB_CHECK_EQ_U(fake.event_count, 0);
}

static void nak_local(void) {
    tb_fake_t fake;
    setup(&fake);
    fault(&fake, TB_FAULT_I2C, 1, 68, TB_FAULT_NAK);
    uint32_t next = fake.core->next_seq;
    for (size_t i = 0; i < TB_I2C_MAX_PENDING + 2u; ++i) {
        uint32_t seq = begin(&fake, 1, 68);
        TB_CHECK_EQ_U(seq, next - 1u);
        take(&fake, seq, TB_I2C_NAK);
        tb_i2c_response_t response = {0};
        TB_CHECK_EQ_U(tb_i2c_take(fake.core, seq, &response), TB_ENOENT);
    }
    uint64_t deadline_ns = UINT64_MAX;
    TB_CHECK_EQ_U(tb_i2c_next_deadline(fake.core, &deadline_ns), TB_ENOENT);
    TB_CHECK_EQ_U(deadline_ns, UINT64_MAX);
    TB_CHECK_EQ_U(fake.frame_count, 0);
    TB_CHECK_EQ_U(tb_link_dropped(fake.core), 0);
    (void)gpio_u8(&fake, TB_GPIO_WRITE, 1, 1);
    TB_CHECK_EQ_U(fake.frames[0].seq, next);
    for (size_t i = 0; i < TB_I2C_MAX_PENDING; ++i) (void)begin(&fake, 2, 68);
    TB_CHECK_EQ_U(fake.frame_count, 1u + TB_I2C_MAX_PENDING);
}

static void nak_pending(void) {
    tb_fake_t fake;
    setup(&fake);
    uint32_t seq = begin(&fake, 1, 68);
    fault(&fake, TB_FAULT_I2C, 1, 68, TB_FAULT_NAK);
    tb_i2c_response_t response = {.status = TB_I2C_OK, .read_len = 2, .data = {1, 2}};
    TB_CHECK_EQ_U(tb_i2c_take(fake.core, seq, &response), TB_EAGAIN);
    TB_CHECK_EQ_U(tb_i2c_complete(fake.core, seq, &response), TB_OK);
    take(&fake, seq, TB_I2C_OK);
    seq = begin(&fake, 1, 68);
    take(&fake, seq, TB_I2C_NAK);
}

static void nak_slot(void) {
    tb_fake_t fake;
    setup(&fake);
    fault(&fake, TB_FAULT_I2C, 1, 68, TB_FAULT_NAK);
    uint32_t sequences[TB_I2C_MAX_PENDING];
    uint32_t next = fake.core->next_seq;
    for (size_t i = 0; i < TB_I2C_MAX_PENDING; ++i) {
        sequences[i] = begin(&fake, 1, 68);
        for (size_t j = 0; j < i; ++j) TB_CHECK(sequences[i] != sequences[j]);
    }
    tb_i2c_request_t request = {.bus = 1, .address = 68, .read_len = 2};
    uint32_t other = UINT32_MAX;
    TB_CHECK_EQ_U(tb_i2c_begin(fake.core, &request, fake.now + 1, &other), TB_ENOSPC);
    TB_CHECK_EQ_U(other, UINT32_MAX);
    TB_CHECK_EQ_U(tb_i2c_cancel(fake.core, sequences[0]), TB_OK);
    TB_CHECK_EQ_U(fake.frame_count, 0);
    other = begin(&fake, 2, 68);
    TB_CHECK_EQ_U(fake.frames[0].seq, next);
    TB_CHECK_EQ_U(other, next);
    for (size_t i = 1; i < TB_I2C_MAX_PENDING; ++i) take(&fake, sequences[i], TB_I2C_NAK);
}

static void nak_wrap(void) {
    tb_fake_t fake;
    setup(&fake);
    fake.core->next_seq = UINT32_MAX;
    uint32_t pending = begin(&fake, 2, 68);
    TB_CHECK_EQ_U(pending, UINT32_MAX);
    fault(&fake, TB_FAULT_I2C, 1, 68, TB_FAULT_NAK);
    uint32_t local = begin(&fake, 1, 68);
    TB_CHECK_EQ_U(local, UINT32_MAX - 1u);
    TB_CHECK_EQ_U(fake.core->next_seq, 0);
    uint32_t other = begin(&fake, 2, 68);
    TB_CHECK_EQ_U(other, 0);
    TB_CHECK_EQ_U(fake.frames[1].seq, 0);
    take(&fake, local, TB_I2C_NAK);
    TB_CHECK_EQ_U(tb_i2c_cancel(fake.core, pending), TB_OK);
    TB_CHECK_EQ_U(tb_i2c_cancel(fake.core, other), TB_OK);
}

static void nak_validation(void) {
    tb_fake_t fake;
    setup(&fake);
    fault(&fake, TB_FAULT_I2C, 1, 68, TB_FAULT_NAK);
    tb_i2c_request_t request = {.bus = 1, .address = 68};
    uint32_t seq = UINT32_MAX;
    TB_CHECK_EQ_U(tb_i2c_begin(fake.core, &request, fake.now + 1, &seq), TB_EINVAL);
    request.read_len = 1;
    TB_CHECK_EQ_U(tb_i2c_begin(fake.core, &request, fake.now, &seq), TB_EINVAL);
    TB_CHECK_EQ_U(seq, UINT32_MAX);
    TB_CHECK_EQ_U(fake.frame_count, 0);
    for (size_t i = 0; i < TB_I2C_MAX_PENDING; ++i) TB_CHECK(!fake.core->i2c[i].occupied);
}

static void i2c_isolation(void) {
    tb_fake_t fake;
    setup(&fake);
    fault(&fake, TB_FAULT_I2C, 1, 68, TB_FAULT_NAK);
    fault(&fake, TB_FAULT_I2C, 255, 127, TB_FAULT_DISCONNECT);
    take(&fake, begin(&fake, 1, 68), TB_I2C_NAK);
    take(&fake, begin(&fake, 255, 127), TB_I2C_NAK);
    const uint8_t buses[] = {1, 1, 2, 254, 255};
    const uint8_t addresses[] = {67, 69, 68, 127, 126};
    for (size_t i = 0; i < sizeof(buses); ++i) {
        uint32_t seq = begin(&fake, buses[i], addresses[i]);
        TB_CHECK_EQ_U(fake.frames[i].type, TB_LINK_I2C_XFER_REQ);
        TB_CHECK_EQ_U(fake.frames[i].payload.i2c_req.bus, buses[i]);
        TB_CHECK_EQ_U(fake.frames[i].payload.i2c_req.address, addresses[i]);
        TB_CHECK_EQ_U(tb_i2c_cancel(fake.core, seq), TB_OK);
    }
    TB_CHECK_EQ_U(read_pin(&fake, 20), 0);
}

static void i2c_fault_bits(void) {
    tb_fake_t fake;
    setup(&fake);
    for (uint8_t address = 64; address < 72; ++address)
        fault(&fake, TB_FAULT_I2C, 1, address,
              address % 2u == 0u ? TB_FAULT_NAK : TB_FAULT_DISCONNECT);
    const uint8_t order[] = {68, 64, 71, 65, 70, 66, 69, 67};
    bool cleared[8] = {false};
    for (size_t i = 0; i < sizeof(order); ++i) {
        fault(&fake, TB_FAULT_I2C, 1, order[i], TB_FAULT_CLEAR);
        cleared[order[i] - 64u] = true;
        for (uint8_t address = 64; address < 72; ++address) {
            size_t frames = fake.frame_count;
            uint32_t seq = begin(&fake, 1, address);
            if (cleared[address - 64u]) {
                TB_CHECK_EQ_U(fake.frame_count, frames + 1u);
                TB_CHECK_EQ_U(fake.frames[frames].type, TB_LINK_I2C_XFER_REQ);
                TB_CHECK_EQ_U(tb_i2c_cancel(fake.core, seq), TB_OK);
            } else {
                take(&fake, seq, TB_I2C_NAK);
                TB_CHECK_EQ_U(fake.frame_count, frames);
            }
        }
    }
}

static void disconnect_pending(void) {
    tb_fake_t fake;
    setup(&fake);
    uint32_t first = begin(&fake, 1, 68), second = begin(&fake, 1, 68);
    uint32_t other_address = begin(&fake, 1, 69), other_bus = begin(&fake, 2, 68);
    fake.frame_count = 0;
    fault(&fake, TB_FAULT_I2C, 1, 68, TB_FAULT_DISCONNECT);
    take(&fake, first, TB_I2C_NAK);
    take(&fake, second, TB_I2C_NAK);
    tb_i2c_response_t response = {0};
    TB_CHECK_EQ_U(tb_i2c_take(fake.core, other_address, &response), TB_EAGAIN);
    TB_CHECK_EQ_U(tb_i2c_take(fake.core, other_bus, &response), TB_EAGAIN);
    take(&fake, begin(&fake, 1, 68), TB_I2C_NAK);
    TB_CHECK_EQ_U(fake.frame_count, 0);
}

static void disconnect_completed(void) {
    tb_fake_t fake;
    setup(&fake);
    uint32_t seq = begin(&fake, 1, 68);
    tb_i2c_response_t response = {.status = TB_I2C_OK, .read_len = 2, .data = {1, 2}};
    TB_CHECK_EQ_U(tb_i2c_complete(fake.core, seq, &response), TB_OK);
    uint32_t pending = begin(&fake, 1, 68);
    fake.now += 100;
    fault(&fake, TB_FAULT_I2C, 1, 68, TB_FAULT_DISCONNECT);
    take(&fake, seq, TB_I2C_OK);
    tb_i2c_expire(fake.core);
    take(&fake, pending, TB_I2C_NAK);
    TB_CHECK_EQ_U(fake.frame_count, 2);
}

static void late_response(void) {
    tb_fake_t fake;
    setup(&fake);
    uint32_t seq = begin(&fake, 1, 68);
    fault(&fake, TB_FAULT_I2C, 1, 68, TB_FAULT_DISCONNECT);
    tb_link_frame_t frame = {.version = TB_LINK_VERSION, .type = TB_LINK_I2C_XFER_RESP,
                            .seq = seq, .payload.i2c_resp = {.status = TB_I2C_OK, .read_len = 2}};
    TB_CHECK_EQ_U(tb_link_receive(fake.core, &frame), TB_ENOENT);
    take(&fake, seq, TB_I2C_NAK);
    TB_CHECK_EQ_U(tb_link_receive(fake.core, &frame), TB_ENOENT);
    fault(&fake, TB_FAULT_I2C, 1, 68, TB_FAULT_CLEAR);
    uint32_t next = begin(&fake, 1, 68);
    TB_CHECK_EQ_U(tb_link_receive(fake.core, &frame), TB_ENOENT);
    frame.seq = next;
    TB_CHECK_EQ_U(tb_link_receive(fake.core, &frame), TB_OK);
    take(&fake, next, TB_I2C_OK);
}

static void i2c_replacement(void) {
    tb_fake_t fake;
    setup(&fake);
    uint32_t seq = begin(&fake, 1, 68);
    fault(&fake, TB_FAULT_I2C, 1, 68, TB_FAULT_NAK);
    fault(&fake, TB_FAULT_I2C, 1, 68, TB_FAULT_DISCONNECT);
    take(&fake, seq, TB_I2C_NAK);
    fault(&fake, TB_FAULT_I2C, 1, 68, TB_FAULT_NAK);
    take(&fake, begin(&fake, 1, 68), TB_I2C_NAK);
    fault(&fake, TB_FAULT_I2C, 1, 68, TB_FAULT_CLEAR);
    seq = begin(&fake, 1, 68);
    TB_CHECK_EQ_U(fake.frame_count, 2);
    TB_CHECK_EQ_U(fake.frames[1].type, TB_LINK_I2C_XFER_REQ);
    TB_CHECK_EQ_U(tb_i2c_cancel(fake.core, seq), TB_OK);
}

static void session_reset(void) {
    tb_fake_t fake;
    setup(&fake);
    register_edges(&fake);
    gpio_fault(&fake, TB_FAULT_STUCK_HIGH);
    (void)gpio_u8(&fake, TB_GPIO_WRITE, 21, 1);
    (void)gpio_u8(&fake, TB_GPIO_SET_SELECT, 21, TB_SELECT_OUTPUT);
    fault(&fake, TB_FAULT_GPIO, 21, 0, TB_FAULT_STUCK_LOW);
    fault(&fake, TB_FAULT_GPIO, 22, 0, TB_FAULT_DISCONNECT);
    TB_CHECK_EQ_U(tb_gpio_input(fake.core, 20, TB_INPUT_HIGH, fake.now), TB_OK);
    fault(&fake, TB_FAULT_I2C, 0, 0, TB_FAULT_NAK);
    fault(&fake, TB_FAULT_I2C, 255, 127, TB_FAULT_DISCONNECT);
    uint32_t completed = begin(&fake, 0, 0);
    (void)gpio_u8(&fake, TB_GPIO_WRITE, 1, 1);
    uint32_t pending = begin(&fake, 1, 68);
    uint32_t next = fake.core->next_seq;
    uint32_t dropped = tb_link_dropped(fake.core);
    fake.frame_count = 0;
    ++fake.now;
    tb_link_session_reset(fake.core);
    TB_CHECK_EQ_U(fake.frame_count, 0);
    TB_CHECK_EQ_U(fake.core->next_seq, next);
    TB_CHECK_EQ_U(tb_link_dropped(fake.core), dropped);
    TB_CHECK_EQ_U(read_pin(&fake, 20), 0);
    TB_CHECK_EQ_U(read_pin(&fake, 21), 1);
    TB_CHECK_EQ_U(fake.event_count, 2);
    TB_CHECK_EQ_U(fake.events[1].edge, TB_EDGE_FALLING);
    TB_CHECK_EQ_U(fake.events[1].t_ns, fake.now);
    take(&fake, completed, TB_I2C_NAK);
    take(&fake, pending, TB_I2C_TIMEOUT);
    fake_connect(&fake, TB_CAP_ALL);
    TB_CHECK_EQ_U(fake.frames[0].seq, next);
    fake.frame_count = 0;
    (void)begin(&fake, 0, 0);
    (void)begin(&fake, 255, 127);
    TB_CHECK_EQ_U(fake.frame_count, 2);
    TB_CHECK_EQ_U(fake.frames[0].type, TB_LINK_I2C_XFER_REQ);
    TB_CHECK_EQ_U(fake.frames[1].type, TB_LINK_I2C_XFER_REQ);
    TB_CHECK_EQ_U(tb_gpio_input(fake.core, 22, TB_INPUT_HIGH, fake.now), TB_OK);
    TB_CHECK_EQ_U(read_pin(&fake, 22), 1);
    TB_CHECK_EQ_U(tb_gpio_input(fake.core, 20, TB_INPUT_HIGH, fake.now), TB_OK);
    TB_CHECK_EQ_U(fake.event_count, 3);
}

static void port_failure(void) {
    tb_fake_t fake;
    setup(&fake);
    register_edges(&fake);
    fake.send_status = TB_EIO;
    fake.event_status = TB_EIO;
    gpio_fault(&fake, TB_FAULT_STUCK_HIGH);
    TB_CHECK_EQ_U(read_pin(&fake, 20), 1);
    TB_CHECK_EQ_U(fake.event_count, 1);
    TB_CHECK_EQ_U(tb_link_dropped(fake.core), 1);
    gpio_fault(&fake, TB_FAULT_CLEAR);
    TB_CHECK_EQ_U(read_pin(&fake, 20), 0);
    TB_CHECK_EQ_U(fake.event_count, 2);
    TB_CHECK_EQ_U(tb_link_dropped(fake.core), 2);
    fault(&fake, TB_FAULT_I2C, 1, 68, TB_FAULT_NAK);
    take(&fake, begin(&fake, 1, 68), TB_I2C_NAK);
    TB_CHECK_EQ_U(tb_link_dropped(fake.core), 2);
}

int main(int argc, char **argv) {
    if (argc == 3) {
        uint8_t kind;
        if (strcmp(argv[2], "disconnect") == 0) kind = TB_FAULT_DISCONNECT;
        else if (strcmp(argv[2], "stuck_low") == 0) kind = TB_FAULT_STUCK_LOW;
        else if (strcmp(argv[2], "stuck_high") == 0) kind = TB_FAULT_STUCK_HIGH;
        else return 1;
        const struct { const char *name; void (*run)(uint8_t); } pending_tests[] = {
            {"pending_release", pending_release}, {"pending_last", pending_last},
            {"pending_notice", pending_notice}, {"pending_replace", pending_replace},
            {"pending_reset", pending_reset}, {"pending_direct", pending_direct}
        };
        for (size_t i = 0; i < sizeof(pending_tests) / sizeof(pending_tests[0]); ++i) {
            if (strcmp(argv[1], pending_tests[i].name) == 0) {
                pending_tests[i].run(kind);
                return tb_test_result();
            }
        }
        return 1;
    }
    if (argc != 2) return 1;
    const struct { const char *name; void (*run)(void); } tests[] = {
        {"negotiation", negotiation}, {"receipt_order", receipt_order},
        {"stuck_reads", stuck_reads}, {"stuck_edges", stuck_edges}, {"stuck_latch", stuck_latch},
        {"stuck_input", stuck_input}, {"disconnect_input", disconnect_input},
        {"pull_notice", fault_pull_notice}, {"write_observations", fault_write_observations},
        {"disconnect_output", disconnect_output}, {"gpio_replacement", gpio_replacement},
        {"clear_no_fault", clear_no_fault}, {"gpio_isolation", gpio_isolation}, {"pwm", pwm_fault},
        {"nak_local", nak_local}, {"nak_pending", nak_pending}, {"nak_slot", nak_slot},
        {"nak_wrap", nak_wrap}, {"nak_validation", nak_validation},
        {"i2c_isolation", i2c_isolation}, {"disconnect_pending", disconnect_pending},
        {"i2c_fault_bits", i2c_fault_bits},
        {"disconnect_completed", disconnect_completed}, {"late_response", late_response},
        {"i2c_replacement", i2c_replacement}, {"session_reset", session_reset},
        {"port_failure", port_failure}
    };
    for (size_t i = 0; i < sizeof(tests) / sizeof(tests[0]); ++i) {
        if (strcmp(argv[1], tests[i].name) == 0) { tests[i].run(); return tb_test_result(); }
    }
    return 1;
}
