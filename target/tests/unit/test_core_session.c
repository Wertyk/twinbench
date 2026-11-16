#include "tb_core_fake.h"
#include "../../core/src/tb_core_internal.h"

static void expect_sequence(const tb_fake_t *fake, uint32_t first) {
    for (size_t i = 0; i < fake->frame_count; ++i) {
        TB_CHECK_EQ_U(fake->frames[i].version, TB_LINK_VERSION);
        TB_CHECK_EQ_U(fake->frames[i].seq, first + (uint32_t)i);
    }
}

static void test_hello_snapshot_includes_only_configured_pwm(void) {
    tb_fake_t fake;
    fake_init(&fake);
    (void)gpio_u8(&fake, TB_GPIO_SET_SELECT, 4, TB_SELECT_ALT5);
    (void)gpio_u8(&fake, TB_GPIO_WRITE, 4, 1);
    (void)gpio_u8(&fake, TB_GPIO_PUD, 4, TB_PULL_DOWN);
    TB_CHECK_EQ_U(tb_gpio_input(fake.core, 4, TB_INPUT_HIGH, 10), TB_OK);
    TB_CHECK_EQ_U(tb_pwm_setup(fake.core, 27, TB_PWM_RANGE, 1000, TB_PWM_MODE_MS), TB_OK);
    TB_CHECK_EQ_U(tb_pwm_setup(fake.core, 2, TB_PWM_RANGE, 50, TB_PWM_MODE_BALANCED), TB_OK);
    TB_CHECK_EQ_U(tb_pwm_duty(fake.core, 2, 77), TB_OK);
    TB_CHECK_EQ_U(fake.frame_count, 0);
    fake.now = 12345;
    fake_connect(&fake, TB_CAP_ALL);
    TB_CHECK_EQ_U(fake.frame_count, 31);
    const tb_link_frame_t *hello = &fake.frames[0];
    TB_CHECK_EQ_U(hello->type, TB_LINK_HELLO);
    TB_CHECK_EQ_U(hello->payload.hello.role, TB_ROLE_TARGET);
    TB_CHECK_EQ_U(hello->payload.hello.gpio_count, TB_GPIO_COUNT);
    TB_CHECK_EQ_U(hello->payload.hello.pwm_range, TB_PWM_RANGE);
    TB_CHECK_EQ_U(hello->payload.hello.capabilities, TB_CAP_GPIO | TB_CAP_PWM | TB_CAP_I2C | TB_CAP_PHYS | TB_CAP_FAULT);
    TB_CHECK_EQ_U(hello->t_ns, fake.now);
    for (uint8_t pin = 0; pin < TB_GPIO_COUNT; ++pin) {
        expect_gpio(&fake.frames[1u + pin], pin, (uint8_t)(pin == 4),
                     pin == 4 ? TB_SELECT_ALT5 : TB_SELECT_INPUT,
                     pin == 4 ? TB_PULL_DOWN : TB_PULL_OFF, fake.now);
    }
    expect_pwm(&fake.frames[29], 2, 77, 50, TB_PWM_MODE_BALANCED, fake.now);
    expect_pwm(&fake.frames[30], 27, 0, 1000, TB_PWM_MODE_MS, fake.now);
    expect_sequence(&fake, hello->seq);
}

static void test_zero_capabilities_still_gets_full_snapshot(void) {
    tb_fake_t fake;
    fake_init(&fake);
    for (uint8_t pin = 0; pin < TB_GPIO_COUNT; ++pin) {
        TB_CHECK_EQ_U(tb_pwm_setup(fake.core, pin, TB_PWM_RANGE, 50, TB_PWM_MODE_MS), TB_OK);
        TB_CHECK_EQ_U(tb_pwm_duty(fake.core, pin, pin), TB_OK);
    }
    fake_connect(&fake, 0);
    TB_CHECK_EQ_U(fake.frame_count, 57);
    for (uint8_t pin = 0; pin < TB_GPIO_COUNT; ++pin) {
        expect_gpio(&fake.frames[1u + pin], pin, 0, TB_SELECT_INPUT, TB_PULL_OFF, fake.now);
        expect_pwm(&fake.frames[29u + pin], pin, pin, 50, TB_PWM_MODE_MS, fake.now);
    }
    expect_sequence(&fake, fake.frames[0].seq);
}

static void test_session_order_and_directions(void) {
    tb_fake_t fake;
    fake_init(&fake);
    tb_link_frame_t frame = host_input(0, TB_INPUT_HIGH, 1, 1);
    TB_CHECK_EQ_U(tb_link_receive(fake.core, &frame), TB_EPROTO);
    frame = (tb_link_frame_t){.version = TB_LINK_VERSION, .type = TB_LINK_TIME_SYNC};
    TB_CHECK_EQ_U(tb_link_receive(fake.core, &frame), TB_EPROTO);
    fake_connect(&fake, TB_CAP_ALL);
    frame = host_hello(TB_CAP_ALL);
    TB_CHECK_EQ_U(tb_link_receive(fake.core, &frame), TB_EPROTO);
    frame = (tb_link_frame_t){.version = TB_LINK_VERSION, .type = TB_LINK_GPIO_OUT};
    TB_CHECK_EQ_U(tb_link_receive(fake.core, &frame), TB_EPROTO);
    frame = (tb_link_frame_t){.version = TB_LINK_VERSION, .type = TB_LINK_PWM,
                             .payload.pwm = {0, TB_PWM_RANGE, 0, 50, TB_PWM_MODE_MS}};
    TB_CHECK_EQ_U(tb_link_receive(fake.core, &frame), TB_EPROTO);
    frame = (tb_link_frame_t){.version = TB_LINK_VERSION, .type = TB_LINK_NOTICE,
                             .payload.notice = {TB_NOTICE_INPUT_APPLIED, 0, 0, 0}};
    TB_CHECK_EQ_U(tb_link_receive(fake.core, &frame), TB_EPROTO);
    frame = (tb_link_frame_t){.version = TB_LINK_VERSION, .type = TB_LINK_I2C_XFER_REQ,
                             .payload.i2c_req = {.write_len = 1}};
    TB_CHECK_EQ_U(tb_link_receive(fake.core, &frame), TB_EPROTO);
    TB_CHECK_EQ_U(fake.frame_count, 29);
    TB_CHECK_EQ_U(gpio_u8(&fake, TB_GPIO_READ, 0, 0), 0);
}

static void test_invalid_hello_does_not_establish_session(void) {
    tb_fake_t fake;
    fake_init(&fake);
    tb_link_frame_t frame = host_hello(TB_CAP_ALL);
    frame.version = TB_LINK_VERSION + 1;
    TB_CHECK_EQ_U(tb_link_receive(fake.core, &frame), TB_EPROTO);
    frame = host_hello(TB_CAP_ALL + 1);
    TB_CHECK_EQ_U(tb_link_receive(fake.core, &frame), TB_EPROTO);
    frame = host_hello(TB_CAP_ALL);
    frame.payload.hello.role = TB_ROLE_TARGET;
    TB_CHECK_EQ_U(tb_link_receive(fake.core, &frame), TB_EPROTO);
    frame.payload.hello.role = 0;
    TB_CHECK_EQ_U(tb_link_receive(fake.core, &frame), TB_EPROTO);
    frame = host_hello(TB_CAP_ALL);
    frame.payload.hello.gpio_count = TB_GPIO_COUNT - 1;
    TB_CHECK_EQ_U(tb_link_receive(fake.core, &frame), TB_EPROTO);
    frame = host_hello(TB_CAP_ALL);
    frame.payload.hello.pwm_range = TB_PWM_RANGE - 1;
    TB_CHECK_EQ_U(tb_link_receive(fake.core, &frame), TB_EPROTO);
    TB_CHECK_EQ_U(fake.frame_count, 0);
    fake_connect(&fake, TB_CAP_ALL);
    TB_CHECK_EQ_U(fake.frame_count, 29);
}

static void test_capability_negotiation_gates_feature_traffic(void) {
    tb_fake_t fake;
    fake_init(&fake);
    fake_connect(&fake, TB_CAP_PWM | TB_CAP_PHYS | TB_CAP_FAULT);
    uint32_t dropped = tb_link_dropped(fake.core);
    uint32_t next_seq = fake.frames[fake.frame_count - 1u].seq + 1u;
    tb_link_frame_t frame = host_input(0, 1, 1, 1);
    TB_CHECK_EQ_U(tb_link_receive(fake.core, &frame), TB_EPROTO);
    frame = (tb_link_frame_t){.version = TB_LINK_VERSION, .type = TB_LINK_I2C_XFER_RESP};
    TB_CHECK_EQ_U(tb_link_receive(fake.core, &frame), TB_EPROTO);
    fake.frame_count = 0;
    fake.send_status = TB_EIO;
    (void)gpio_u8(&fake, TB_GPIO_WRITE, 0, 1);
    TB_CHECK_EQ_U(fake.frame_count, 0);
    TB_CHECK_EQ_U(tb_link_dropped(fake.core), dropped);
    TB_CHECK_EQ_U(tb_pwm_setup(fake.core, 0, TB_PWM_RANGE, 50, TB_PWM_MODE_MS), TB_OK);
    TB_CHECK_EQ_U(fake.frame_count, 1);
    TB_CHECK_EQ_U(fake.frames[0].seq, next_seq);
    TB_CHECK_EQ_U(tb_link_dropped(fake.core), dropped + 1u);
    fake.send_status = TB_OK;
    tb_link_session_reset(fake.core);
    fake.frame_count = 0;
    fake_connect(&fake, TB_CAP_GPIO | TB_CAP_I2C);
    TB_CHECK_EQ_U(tb_link_receive(fake.core, &frame), TB_ENOENT);
    dropped = tb_link_dropped(fake.core);
    next_seq = fake.frames[fake.frame_count - 1u].seq + 1u;
    fake.frame_count = 0;
    fake.send_status = TB_EIO;
    TB_CHECK_EQ_U(tb_pwm_duty(fake.core, 0, 33), TB_OK);
    TB_CHECK_EQ_U(fake.frame_count, 0);
    TB_CHECK_EQ_U(tb_link_dropped(fake.core), dropped);
    frame = host_input(0, 1, 1, 1);
    TB_CHECK_EQ_U(tb_link_receive(fake.core, &frame), TB_OK);
    TB_CHECK_EQ_U(fake.frame_count, 1);
    TB_CHECK_EQ_U(fake.frames[0].seq, next_seq);
    TB_CHECK_EQ_U(tb_link_dropped(fake.core), dropped + 1u);
}

static void test_reserved_features_and_unknown_i2c_keep_session(void) {
    tb_fake_t fake;
    fake_init(&fake);
    fake_connect(&fake, TB_CAP_ALL);
    tb_link_frame_t frame = {.version = TB_LINK_VERSION, .type = TB_LINK_PHYS,
                             .payload.phys = {0, TB_PHYS_DISTANCE_MM, UINT32_MAX}};
    TB_CHECK_EQ_U(tb_link_receive(fake.core, &frame), TB_ENOTSUP);
    frame = (tb_link_frame_t){.version = TB_LINK_VERSION, .type = TB_LINK_FAULT,
                             .payload.fault = {TB_FAULT_GPIO, 0, 0, TB_FAULT_CLEAR}};
    TB_CHECK_EQ_U(tb_link_receive(fake.core, &frame), TB_OK);
    frame = (tb_link_frame_t){.version = TB_LINK_VERSION, .type = TB_LINK_I2C_XFER_RESP,
                             .seq = 77, .payload.i2c_resp = {.status = TB_I2C_OK}};
    TB_CHECK_EQ_U(tb_link_receive(fake.core, &frame), TB_ENOENT);
    frame.payload.i2c_resp.status = TB_I2C_TIMEOUT;
    TB_CHECK_EQ_U(tb_link_receive(fake.core, &frame), TB_ENOENT);
    frame = host_input(0, TB_INPUT_HIGH, 1, 1);
    TB_CHECK_EQ_U(tb_link_receive(fake.core, &frame), TB_OK);
    TB_CHECK_EQ_U(gpio_u8(&fake, TB_GPIO_READ, 0, 0), 1);
}

static void test_caller_built_frames_are_validated(void) {
    tb_fake_t fake;
    fake_init(&fake);
    fake_connect(&fake, TB_CAP_ALL);
    fake.frame_count = 0;
    tb_link_frame_t frame = host_input(TB_GPIO_COUNT, 0, 0, 0);
    TB_CHECK_EQ_U(tb_link_receive(fake.core, &frame), TB_EPROTO);
    frame = host_input(0, TB_INPUT_RELEASE + 1, 0, 0);
    TB_CHECK_EQ_U(tb_link_receive(fake.core, &frame), TB_EPROTO);
    frame = host_input(0, 1, 0, 0);
    frame.version = 0;
    TB_CHECK_EQ_U(tb_link_receive(fake.core, &frame), TB_EPROTO);
    frame.type = 255;
    frame.version = TB_LINK_VERSION;
    TB_CHECK_EQ_U(tb_link_receive(fake.core, &frame), TB_EPROTO);
    frame = (tb_link_frame_t){.version = TB_LINK_VERSION, .type = TB_LINK_PHYS,
                             .payload.phys = {0, 0, 0}};
    TB_CHECK_EQ_U(tb_link_receive(fake.core, &frame), TB_EPROTO);
    frame = (tb_link_frame_t){.version = TB_LINK_VERSION, .type = TB_LINK_FAULT,
                             .payload.fault = {TB_FAULT_GPIO, 0, 1, TB_FAULT_CLEAR}};
    TB_CHECK_EQ_U(tb_link_receive(fake.core, &frame), TB_EPROTO);
    frame = (tb_link_frame_t){.version = TB_LINK_VERSION, .type = TB_LINK_I2C_XFER_RESP,
                             .payload.i2c_resp = {.status = TB_I2C_NAK, .read_len = 1}};
    TB_CHECK_EQ_U(tb_link_receive(fake.core, &frame), TB_EPROTO);
    frame.payload.i2c_resp.status = TB_I2C_OK;
    frame.payload.i2c_resp.read_len = TB_I2C_MAX_DATA + 1;
    TB_CHECK_EQ_U(tb_link_receive(fake.core, &frame), TB_EPROTO);
    frame = (tb_link_frame_t){.version = TB_LINK_VERSION, .type = TB_LINK_TIME_SYNC,
                             .payload.time_sync = {TB_SYNC_RESPONSE + 1, 0}};
    TB_CHECK_EQ_U(tb_link_receive(fake.core, &frame), TB_EPROTO);
    TB_CHECK_EQ_U(tb_link_receive(NULL, &frame), TB_EINVAL);
    TB_CHECK_EQ_U(tb_link_receive(fake.core, NULL), TB_EINVAL);
    TB_CHECK_EQ_U(fake.frame_count, 0);
    TB_CHECK_EQ_U(gpio_u8(&fake, TB_GPIO_READ, 0, 0), 0);
}

static void test_time_sync_echo_does_not_consume_seq(void) {
    tb_fake_t fake;
    fake_init(&fake);
    fake_connect(&fake, 0);
    uint32_t next = fake.frames[28].seq + 1u;
    fake.frame_count = 0;
    tb_link_frame_t request = {.version = TB_LINK_VERSION, .type = TB_LINK_TIME_SYNC,
        .seq = UINT32_MAX, .t_ns = 1, .payload.time_sync = {TB_SYNC_REQUEST, UINT64_MAX}};
    fake.now = 987654321;
    TB_CHECK_EQ_U(tb_link_receive(fake.core, &request), TB_OK);
    TB_CHECK_EQ_U(fake.frame_count, 1);
    TB_CHECK_EQ_U(fake.frames[0].type, TB_LINK_TIME_SYNC);
    TB_CHECK_EQ_U(fake.frames[0].seq, request.seq);
    TB_CHECK_EQ_U(fake.frames[0].t_ns, fake.now);
    TB_CHECK_EQ_U(fake.frames[0].payload.time_sync.mode, TB_SYNC_RESPONSE);
    TB_CHECK_EQ_U(fake.frames[0].payload.time_sync.host_ns, UINT64_MAX);
    request.payload.time_sync.mode = TB_SYNC_RESPONSE;
    TB_CHECK_EQ_U(tb_link_receive(fake.core, &request), TB_EPROTO);
    tb_link_session_reset(fake.core);
    fake.frame_count = 0;
    fake_connect(&fake, TB_CAP_ALL);
    TB_CHECK_EQ_U(fake.frames[0].seq, next);
}

static void test_observations_before_hello_drop_without_seq(void) {
    tb_fake_t fake;
    fake_init(&fake);
    uint32_t next = fake.core->next_seq;
    (void)gpio_u8(&fake, TB_GPIO_SET_SELECT, 0, TB_SELECT_OUTPUT);
    (void)gpio_u8(&fake, TB_GPIO_WRITE, 0, 1);
    (void)gpio_u8(&fake, TB_GPIO_PUD, 1, TB_PULL_UP);
    TB_CHECK_EQ_U(tb_gpio_input(fake.core, 1, TB_INPUT_LOW, 10), TB_OK);
    TB_CHECK_EQ_U(tb_pwm_setup(fake.core, 2, TB_PWM_RANGE, 50, TB_PWM_MODE_MS), TB_OK);
    TB_CHECK_EQ_U(tb_pwm_duty(fake.core, 2, 99), TB_OK);
    TB_CHECK_EQ_U(tb_link_dropped(fake.core), 7);
    TB_CHECK_EQ_U(fake.frame_count, 0);
    fake_connect(&fake, TB_CAP_ALL);
    TB_CHECK_EQ_U(fake.frames[0].seq, next);
    expect_gpio(&fake.frames[1], 0, 1, TB_SELECT_OUTPUT, TB_PULL_OFF, fake.now);
    expect_pwm(&fake.frames[29], 2, 99, 50, TB_PWM_MODE_MS, fake.now);
    TB_CHECK_EQ_U(tb_link_dropped(fake.core), 7);
}

static void test_send_failures_commit_and_count_every_frame(void) {
    tb_fake_t fake;
    fake_init(&fake);
    fake_connect(&fake, TB_CAP_ALL);
    uint32_t next = fake.frames[28].seq + 1u;
    fake.frame_count = 0;
    fake.send_status = TB_EIO;
    (void)gpio_u8(&fake, TB_GPIO_SET_SELECT, 0, TB_SELECT_OUTPUT);
    (void)gpio_u8(&fake, TB_GPIO_WRITE, 0, 1);
    TB_CHECK_EQ_U(gpio_u8(&fake, TB_GPIO_READ, 0, 0), 1);
    (void)gpio_u8(&fake, TB_GPIO_PUD, 1, TB_PULL_UP);
    TB_CHECK_EQ_U(tb_pwm_setup(fake.core, 2, TB_PWM_RANGE, 50, TB_PWM_MODE_BALANCED), TB_OK);
    TB_CHECK_EQ_U(tb_pwm_duty(fake.core, 2, 1024), TB_OK);
    tb_link_frame_t input = host_input(1, TB_INPUT_LOW, 8, 10);
    TB_CHECK_EQ_U(tb_link_receive(fake.core, &input), TB_OK);
    TB_CHECK_EQ_U(gpio_u8(&fake, TB_GPIO_READ, 1, 0), 0);
    TB_CHECK_EQ_U(tb_gpio_input(fake.core, 1, TB_INPUT_HIGH, 20), TB_OK);
    TB_CHECK_EQ_U(fake.frame_count, 8);
    TB_CHECK_EQ_U(tb_link_dropped(fake.core), 8);
    expect_sequence(&fake, next);
    tb_link_frame_t sync = {.version = TB_LINK_VERSION, .type = TB_LINK_TIME_SYNC, .seq = 123};
    TB_CHECK_EQ_U(tb_link_receive(fake.core, &sync), TB_OK);
    TB_CHECK_EQ_U(tb_link_dropped(fake.core), 9);
    fake.send_status = TB_OK;
    tb_link_session_reset(fake.core);
    fake.frame_count = 0;
    fake_connect(&fake, TB_CAP_ALL);
    TB_CHECK_EQ_U(fake.frames[0].seq, next + 8u);
    expect_gpio(&fake.frames[1], 0, 1, TB_SELECT_OUTPUT, TB_PULL_OFF, fake.now);
    expect_gpio(&fake.frames[2], 1, 0, TB_SELECT_INPUT, TB_PULL_UP, fake.now);
    expect_pwm(&fake.frames[29], 2, 1024, 50, TB_PWM_MODE_BALANCED, fake.now);
    TB_CHECK_EQ_U(tb_link_dropped(fake.core), 9);
}

static void test_snapshot_enqueue_failures_and_dropped_saturation(void) {
    tb_fake_t fake;
    fake_init(&fake);
    for (uint8_t pin = 0; pin < TB_GPIO_COUNT; ++pin)
        TB_CHECK_EQ_U(tb_pwm_setup(fake.core, pin, TB_PWM_RANGE, 50, TB_PWM_MODE_MS), TB_OK);
    uint32_t before = tb_link_dropped(fake.core);
    fake.send_status = TB_EIO;
    fake_connect(&fake, TB_CAP_ALL);
    TB_CHECK_EQ_U(fake.frame_count, 57);
    TB_CHECK_EQ_U(tb_link_dropped(fake.core), before + 57u);
    expect_sequence(&fake, fake.frames[0].seq);
    fake.core->dropped = UINT32_MAX - 1u;
    TB_CHECK_EQ_U(tb_gpio_input(fake.core, 0, TB_INPUT_LOW, 10), TB_OK);
    TB_CHECK_EQ_U(tb_link_dropped(fake.core), UINT32_MAX);
    TB_CHECK_EQ_U(tb_gpio_input(fake.core, 0, TB_INPUT_LOW, 11), TB_OK);
    TB_CHECK_EQ_U(tb_link_dropped(fake.core), UINT32_MAX);
    tb_link_session_reset(fake.core);
    TB_CHECK_EQ_U(tb_link_dropped(fake.core), UINT32_MAX);
}

static void test_reset_releases_inputs_preserves_sample_and_subscriptions(void) {
    tb_fake_t fake;
    fake_init(&fake);
    fake_connect(&fake, TB_CAP_ALL);
    tb_event_registration_t event = {7, UINT64_MAX, TB_EDGE_BOTH};
    for (uint8_t pin = 0; pin < 4; ++pin) {
        (void)gpio_u8(&fake, TB_GPIO_WRITE, pin, 1);
        (void)gpio_u8(&fake, TB_GPIO_PUD, pin, pin == 0 ? TB_PULL_UP : TB_PULL_DOWN);
        TB_CHECK_EQ_U(tb_event_add(fake.core, pin, &event), TB_OK);
        TB_CHECK_EQ_U(tb_gpio_input(fake.core, pin, pin == 0 ? TB_INPUT_LOW : TB_INPUT_HIGH, 10), TB_OK);
    }
    (void)gpio_u8(&fake, TB_GPIO_SET_SELECT, 2, TB_SELECT_OUTPUT);
    (void)gpio_u8(&fake, TB_GPIO_SET_SELECT, 3, TB_SELECT_ALT5);
    TB_CHECK_EQ_U(tb_pwm_setup(fake.core, 2, TB_PWM_RANGE, UINT32_MAX, TB_PWM_MODE_BALANCED), TB_OK);
    TB_CHECK_EQ_U(tb_pwm_duty(fake.core, 2, 1000), TB_OK);
    uint32_t next = fake.frames[fake.frame_count - 1u].seq + 1u;
    uint32_t dropped = tb_link_dropped(fake.core);
    fake.frame_count = 0;
    fake.event_count = 0;
    fake.now = 777;
    fake.event_status = TB_EIO;
    tb_link_session_reset(fake.core);
    TB_CHECK_EQ_U(fake.frame_count, 0);
    TB_CHECK_EQ_U(fake.event_count, 2);
    for (size_t i = 0; i < 2; ++i) {
        TB_CHECK_EQ_U(fake.events[i].pin, i);
        TB_CHECK_EQ_U(fake.events[i].owner, event.owner);
        TB_CHECK_EQ_U(fake.events[i].token, event.token);
        TB_CHECK_EQ_U(fake.events[i].t_ns, fake.now);
        TB_CHECK_EQ_U(fake.events[i].edge, i == 0 ? TB_EDGE_RISING : TB_EDGE_FALLING);
        TB_CHECK_EQ_U(fake.events[i].level, i == 0 ? 1 : 0);
    }
    TB_CHECK_EQ_U(gpio_u8(&fake, TB_GPIO_READ, 0, 0), 1);
    TB_CHECK_EQ_U(gpio_u8(&fake, TB_GPIO_READ, 1, 0), 0);
    TB_CHECK_EQ_U(gpio_u8(&fake, TB_GPIO_READ, 2, 0), 1);
    TB_CHECK_EQ_U(gpio_u8(&fake, TB_GPIO_READ, 3, 0), 1);
    TB_CHECK_EQ_U(tb_link_dropped(fake.core), dropped);
    tb_link_session_reset(fake.core);
    TB_CHECK_EQ_U(fake.event_count, 2);
    tb_link_frame_t input = host_input(0, 0, 10, 0);
    TB_CHECK_EQ_U(tb_link_receive(fake.core, &input), TB_EPROTO);
    fake_connect(&fake, TB_CAP_ALL);
    TB_CHECK_EQ_U(fake.frames[0].type, TB_LINK_HELLO);
    TB_CHECK_EQ_U(fake.frames[0].seq, next);
    expect_sequence(&fake, next);
    expect_gpio(&fake.frames[1], 0, 1, TB_SELECT_INPUT, TB_PULL_UP, fake.now);
    expect_gpio(&fake.frames[3], 2, 1, TB_SELECT_OUTPUT, TB_PULL_DOWN, fake.now);
    expect_gpio(&fake.frames[4], 3, 1, TB_SELECT_ALT5, TB_PULL_DOWN, fake.now);
    expect_pwm(&fake.frames[29], 2, 1000, UINT32_MAX, TB_PWM_MODE_BALANCED, fake.now);
    TB_CHECK_EQ_U(tb_event_add(fake.core, 0, &event), TB_EBUSY);
    TB_CHECK_EQ_U(tb_link_receive(fake.core, &input), TB_OK);
    TB_CHECK_EQ_U(fake.event_count, 3);
    /* Noninput host drives were released too, without delivering their edges. */
    (void)gpio_u8(&fake, TB_GPIO_SET_SELECT, 2, TB_SELECT_INPUT);
    (void)gpio_u8(&fake, TB_GPIO_SET_SELECT, 3, TB_SELECT_INPUT);
    TB_CHECK_EQ_U(gpio_u8(&fake, TB_GPIO_READ, 2, 0), 0);
    TB_CHECK_EQ_U(gpio_u8(&fake, TB_GPIO_READ, 3, 0), 0);
}

static void test_lifetime_seq_wraps_through_reset(void) {
    tb_fake_t fake;
    fake_init(&fake);
    /* Seed the private counter instead of executing 2^32 send attempts. */
    fake.core->next_seq = UINT32_MAX - 1u;
    fake_connect(&fake, TB_CAP_ALL);
    TB_CHECK_EQ_U(fake.frames[0].seq, UINT32_MAX - 1u);
    TB_CHECK_EQ_U(fake.frames[1].seq, UINT32_MAX);
    TB_CHECK_EQ_U(fake.frames[2].seq, 0);
    expect_sequence(&fake, UINT32_MAX - 1u);
    uint32_t next = fake.frames[28].seq + 1u;
    tb_link_session_reset(fake.core);
    fake.frame_count = 0;
    (void)gpio_u8(&fake, TB_GPIO_WRITE, 0, 1);
    fake_connect(&fake, TB_CAP_ALL);
    TB_CHECK_EQ_U(fake.frames[0].type, TB_LINK_HELLO);
    TB_CHECK_EQ_U(fake.frames[0].seq, next);
    expect_sequence(&fake, next);
    tb_link_session_reset(fake.core);
    fake.core->next_seq = UINT32_MAX;
    fake.frame_count = 0;
    fake_connect(&fake, TB_CAP_ALL);
    TB_CHECK_EQ_U(fake.frames[0].seq, UINT32_MAX);
    TB_CHECK_EQ_U(fake.frames[1].seq, 0);
    expect_sequence(&fake, UINT32_MAX);
}

int main(void) {
    test_hello_snapshot_includes_only_configured_pwm();
    test_zero_capabilities_still_gets_full_snapshot();
    test_session_order_and_directions();
    test_invalid_hello_does_not_establish_session();
    test_capability_negotiation_gates_feature_traffic();
    test_reserved_features_and_unknown_i2c_keep_session();
    test_caller_built_frames_are_validated();
    test_time_sync_echo_does_not_consume_seq();
    test_observations_before_hello_drop_without_seq();
    test_send_failures_commit_and_count_every_frame();
    test_snapshot_enqueue_failures_and_dropped_saturation();
    test_reset_releases_inputs_preserves_sample_and_subscriptions();
    test_lifetime_seq_wraps_through_reset();
    printf("Core state: %zu bytes; alignment: %zu; storage: %u bytes\n",
           sizeof(struct tb_core), _Alignof(struct tb_core), TB_CORE_STORAGE_SIZE);
    return tb_test_result();
}
