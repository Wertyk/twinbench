#include "tb_core_fake.h"

static void test_initial_state_and_all_selects(void) {
    tb_fake_t fake;
    fake_init(&fake);
    TB_CHECK_EQ_U(fake.frame_count, 0);
    TB_CHECK_EQ_U(fake.event_count, 0);
    TB_CHECK_EQ_U(fake.now_calls, 0);
    TB_CHECK_EQ_U(tb_link_dropped(fake.core), 0);
    for (uint8_t pin = 0; pin < TB_GPIO_COUNT; ++pin) {
        TB_CHECK_EQ_U(gpio_u8(&fake, TB_GPIO_GET_SELECT, pin, 0), TB_SELECT_INPUT);
        TB_CHECK_EQ_U(gpio_u8(&fake, TB_GPIO_READ, pin, 0), 0);
        for (uint8_t select = TB_SELECT_OUTPUT; select <= TB_SELECT_ALT5; ++select) {
            TB_CHECK_EQ_U(gpio_u8(&fake, TB_GPIO_SET_SELECT, pin, select), select - 1u);
            TB_CHECK_EQ_U(gpio_u8(&fake, TB_GPIO_GET_SELECT, pin, 0), select);
        }
        TB_CHECK_EQ_U(gpio_u8(&fake, TB_GPIO_SET_SELECT, pin, TB_SELECT_INPUT), TB_SELECT_ALT5);
    }
    TB_CHECK_EQ_U(fake.frame_count, 0);
}

static void test_all_pins_latches_and_pulls(void) {
    tb_fake_t fake;
    fake_init(&fake);
    fake_connect(&fake, TB_CAP_ALL);
    for (uint8_t pin = 0; pin < TB_GPIO_COUNT; ++pin) {
        fake.frame_count = 0;
        TB_CHECK_EQ_U(gpio_u8(&fake, TB_GPIO_WRITE, pin, 1), 0);
        TB_CHECK_EQ_U(gpio_u8(&fake, TB_GPIO_READ, pin, 0), 0);
        (void)gpio_u8(&fake, TB_GPIO_SET_SELECT, pin, TB_SELECT_OUTPUT);
        TB_CHECK_EQ_U(gpio_u8(&fake, TB_GPIO_READ, pin, 0), 1);
        (void)gpio_u8(&fake, TB_GPIO_WRITE, pin, 0);
        TB_CHECK_EQ_U(gpio_u8(&fake, TB_GPIO_READ, pin, 0), 0);
        (void)gpio_u8(&fake, TB_GPIO_SET_SELECT, pin, TB_SELECT_INPUT);
        (void)gpio_u8(&fake, TB_GPIO_PUD, pin, TB_PULL_UP);
        TB_CHECK_EQ_U(gpio_u8(&fake, TB_GPIO_READ, pin, 0), 1);
        (void)gpio_u8(&fake, TB_GPIO_PUD, pin, TB_PULL_DOWN);
        TB_CHECK_EQ_U(gpio_u8(&fake, TB_GPIO_READ, pin, 0), 0);
        (void)gpio_u8(&fake, TB_GPIO_PUD, pin, TB_PULL_OFF);
        TB_CHECK_EQ_U(gpio_u8(&fake, TB_GPIO_READ, pin, 0), 0);
        TB_CHECK_EQ_U(fake.frame_count, 10);
        expect_gpio(&fake.frames[0], pin, 1, TB_SELECT_INPUT, TB_PULL_OFF, fake.now);
        expect_gpio(&fake.frames[1], pin, 1, TB_SELECT_OUTPUT, TB_PULL_OFF, fake.now);
        expect_gpio(&fake.frames[4], pin, 0, TB_SELECT_INPUT, TB_PULL_UP, fake.now);
        expect_notice(&fake.frames[5], pin, 1, fake.now, 0);
        expect_notice(&fake.frames[9], pin, 0, fake.now, 0);
    }
    TB_CHECK_EQ_U(tb_link_dropped(fake.core), 0);
}

static void test_unchanged_gpio_has_no_observation(void) {
    tb_fake_t fake;
    fake_init(&fake);
    fake_connect(&fake, TB_CAP_ALL);
    fake.frame_count = 0;
    (void)gpio_u8(&fake, TB_GPIO_SET_SELECT, 0, TB_SELECT_INPUT);
    (void)gpio_u8(&fake, TB_GPIO_WRITE, 0, 0);
    (void)gpio_u8(&fake, TB_GPIO_PUD, 0, TB_PULL_OFF);
    TB_CHECK_EQ_U(fake.frame_count, 0);
}

static void test_input_drive_release_and_output_latch(void) {
    tb_fake_t fake;
    fake_init(&fake);
    fake_connect(&fake, TB_CAP_ALL);
    (void)gpio_u8(&fake, TB_GPIO_PUD, 3, TB_PULL_UP);
    (void)gpio_u8(&fake, TB_GPIO_WRITE, 3, 1);
    TB_CHECK_EQ_U(tb_gpio_input(fake.core, 3, TB_INPUT_LOW, 222), TB_OK);
    TB_CHECK_EQ_U(gpio_u8(&fake, TB_GPIO_READ, 3, 0), 0);
    (void)gpio_u8(&fake, TB_GPIO_SET_SELECT, 3, TB_SELECT_OUTPUT);
    TB_CHECK_EQ_U(gpio_u8(&fake, TB_GPIO_READ, 3, 0), 1);
    (void)gpio_u8(&fake, TB_GPIO_SET_SELECT, 3, TB_SELECT_ALT0);
    TB_CHECK_EQ_U(gpio_u8(&fake, TB_GPIO_READ, 3, 0), 1);
    (void)gpio_u8(&fake, TB_GPIO_SET_SELECT, 3, TB_SELECT_INPUT);
    TB_CHECK_EQ_U(gpio_u8(&fake, TB_GPIO_READ, 3, 0), 0);
    fake.frame_count = 0;
    TB_CHECK_EQ_U(tb_gpio_input(fake.core, 3, TB_INPUT_RELEASE, 333), TB_OK);
    TB_CHECK_EQ_U(gpio_u8(&fake, TB_GPIO_READ, 3, 0), 1);
    expect_notice(&fake.frames[0], 3, 1, 333, 0);
    (void)gpio_u8(&fake, TB_GPIO_PUD, 3, TB_PULL_OFF);
    TB_CHECK_EQ_U(tb_gpio_input(fake.core, 3, TB_INPUT_HIGH, 444), TB_OK);
    TB_CHECK_EQ_U(gpio_u8(&fake, TB_GPIO_READ, 3, 0), 1);
    TB_CHECK_EQ_U(tb_gpio_input(fake.core, 3, TB_INPUT_RELEASE, 555), TB_OK);
    TB_CHECK_EQ_U(gpio_u8(&fake, TB_GPIO_READ, 3, 0), 0);
}

static void test_pull_on_driven_input_only_reports_gpio(void) {
    tb_fake_t fake;
    fake_init(&fake);
    fake_connect(&fake, TB_CAP_ALL);
    TB_CHECK_EQ_U(tb_gpio_input(fake.core, 5, TB_INPUT_HIGH, 10), TB_OK);
    fake.frame_count = 0;
    (void)gpio_u8(&fake, TB_GPIO_PUD, 5, TB_PULL_DOWN);
    TB_CHECK_EQ_U(gpio_u8(&fake, TB_GPIO_READ, 5, 0), 1);
    TB_CHECK_EQ_U(fake.frame_count, 1);
    expect_gpio(&fake.frames[0], 5, 0, TB_SELECT_INPUT, TB_PULL_DOWN, fake.now);
    (void)gpio_u8(&fake, TB_GPIO_SET_SELECT, 5, TB_SELECT_OUTPUT);
    fake.frame_count = 0;
    (void)gpio_u8(&fake, TB_GPIO_PUD, 5, TB_PULL_UP);
    TB_CHECK_EQ_U(fake.frame_count, 1);
}

static void test_invalid_commands_leave_state_and_result(void) {
    tb_fake_t fake;
    fake_init(&fake);
    fake_connect(&fake, TB_CAP_ALL);
    fake.frame_count = 0;
    const tb_gpio_command_t commands[] = {
        {.kind = 0, .pin = 0}, {.kind = 255, .pin = 0},
        {.kind = TB_GPIO_READ, .pin = TB_GPIO_COUNT}, {.kind = TB_GPIO_WRITE, .pin = 255},
        {.kind = TB_GPIO_SET_SELECT, .argument.select = TB_SELECT_ALT5 + 1},
        {.kind = TB_GPIO_WRITE, .argument.level = 2},
        {.kind = TB_GPIO_PUD, .argument.pull = TB_PULL_UP + 1}
    };
    for (size_t i = 0; i < sizeof(commands) / sizeof(commands[0]); ++i) {
        tb_gpio_result_t result = {123};
        TB_CHECK_EQ_U(tb_gpio_execute(fake.core, &commands[i], &result), TB_EINVAL);
        TB_CHECK_EQ_U(result.value, 123);
    }
    TB_CHECK_EQ_U(tb_gpio_input(fake.core, TB_GPIO_COUNT, 0, 1), TB_EINVAL);
    TB_CHECK_EQ_U(tb_gpio_input(fake.core, 0, TB_INPUT_RELEASE + 1, 1), TB_EINVAL);
    TB_CHECK_EQ_U(gpio_u8(&fake, TB_GPIO_GET_SELECT, 0, 0), TB_SELECT_INPUT);
    TB_CHECK_EQ_U(gpio_u8(&fake, TB_GPIO_READ, 0, 0), 0);
    TB_CHECK_EQ_U(fake.frame_count, 0);
    TB_CHECK_EQ_U(fake.event_count, 0);
}

static void test_init_requires_ports_and_keeps_output_on_error(void) {
    tb_fake_t fake;
    fake_init(&fake);
    tb_ports_t ports = {&fake, fake_now, fake_event, fake_send};
    tb_core_t *output = fake.core;
    TB_CHECK_EQ_U(tb_core_init(NULL, &ports, &output), TB_EINVAL);
    TB_CHECK_EQ_U(tb_core_init(&fake.storage, NULL, &output), TB_EINVAL);
    TB_CHECK_EQ_U(tb_core_init(&fake.storage, &ports, NULL), TB_EINVAL);
    ports.now_ns = NULL;
    TB_CHECK_EQ_U(tb_core_init(&fake.storage, &ports, &output), TB_EINVAL);
    ports.now_ns = fake_now;
    ports.deliver_event = NULL;
    TB_CHECK_EQ_U(tb_core_init(&fake.storage, &ports, &output), TB_EINVAL);
    ports.deliver_event = fake_event;
    ports.link_send = NULL;
    TB_CHECK_EQ_U(tb_core_init(&fake.storage, &ports, &output), TB_EINVAL);
    TB_CHECK(output == fake.core);
    tb_gpio_command_t command = {.kind = TB_GPIO_READ};
    tb_gpio_result_t result = {0};
    TB_CHECK_EQ_U(tb_gpio_execute(NULL, &command, &result), TB_EINVAL);
    TB_CHECK_EQ_U(tb_gpio_execute(fake.core, NULL, &result), TB_EINVAL);
    TB_CHECK_EQ_U(tb_gpio_execute(fake.core, &command, NULL), TB_EINVAL);
    TB_CHECK_EQ_U(tb_gpio_input(NULL, 0, 0, 0), TB_EINVAL);
}

static void test_two_cores_are_independent(void) {
    tb_fake_t first, second;
    fake_init(&first);
    fake_init(&second);
    (void)gpio_u8(&first, TB_GPIO_PUD, 0, TB_PULL_UP);
    TB_CHECK_EQ_U(gpio_u8(&first, TB_GPIO_READ, 0, 0), 1);
    TB_CHECK_EQ_U(gpio_u8(&second, TB_GPIO_READ, 0, 0), 0);
    TB_CHECK_EQ_U(tb_link_dropped(second.core), 0);
    fake_connect(&first, TB_CAP_ALL);
    fake_connect(&second, TB_CAP_ALL);
    TB_CHECK_EQ_U(first.frames[0].seq, second.frames[0].seq);
    TB_CHECK_EQ_U(second.frames[1].payload.gpio_out.pull, TB_PULL_OFF);
}

static void test_official_led_blink_command_sequence(void) {
    tb_fake_t fake;
    fake_init(&fake);
    fake_connect(&fake, TB_CAP_ALL);
    fake.frame_count = 0;
    /* led-blink.c: GPIO16 OUTPUT, then alternating LOW/HIGH writes. */
    (void)gpio_u8(&fake, TB_GPIO_SET_SELECT, 16, TB_SELECT_OUTPUT);
    (void)gpio_u8(&fake, TB_GPIO_WRITE, 16, 0);
    (void)gpio_u8(&fake, TB_GPIO_WRITE, 16, 1);
    TB_CHECK_EQ_U(gpio_u8(&fake, TB_GPIO_READ, 16, 0), 1);
    (void)gpio_u8(&fake, TB_GPIO_WRITE, 16, 0);
    TB_CHECK_EQ_U(gpio_u8(&fake, TB_GPIO_READ, 16, 0), 0);
    TB_CHECK_EQ_U(fake.frame_count, 3);
    expect_gpio(&fake.frames[0], 16, 0, TB_SELECT_OUTPUT, TB_PULL_OFF, fake.now);
    expect_gpio(&fake.frames[1], 16, 1, TB_SELECT_OUTPUT, TB_PULL_OFF, fake.now);
    expect_gpio(&fake.frames[2], 16, 0, TB_SELECT_OUTPUT, TB_PULL_OFF, fake.now);
}

static void test_official_pir_reads_then_writes_led(void) {
    tb_fake_t fake;
    fake_init(&fake);
    fake_connect(&fake, TB_CAP_ALL);
    /* pir-sensor.c: GPIO20 OUTPUT, GPIO21 INPUT, READ controls the LED WRITE. */
    (void)gpio_u8(&fake, TB_GPIO_SET_SELECT, 20, TB_SELECT_OUTPUT);
    (void)gpio_u8(&fake, TB_GPIO_SET_SELECT, 21, TB_SELECT_INPUT);
    fake.frame_count = 0;
    for (uint8_t level = 0; level <= 1; ++level) {
        tb_link_frame_t input = host_input(21, level, level, 1);
        TB_CHECK_EQ_U(tb_link_receive(fake.core, &input), TB_OK);
        uint32_t read = gpio_u8(&fake, TB_GPIO_READ, 21, 0);
        TB_CHECK_EQ_U(read, level);
        (void)gpio_u8(&fake, TB_GPIO_WRITE, 20, (uint8_t)read);
        TB_CHECK_EQ_U(gpio_u8(&fake, TB_GPIO_READ, 20, 0), level);
    }
    TB_CHECK_EQ_U(fake.frame_count, 3);
    expect_notice(&fake.frames[0], 21, 0, fake.now, 0);
    expect_notice(&fake.frames[1], 21, 1, fake.now, 1);
    expect_gpio(&fake.frames[2], 20, 1, TB_SELECT_OUTPUT, TB_PULL_OFF, fake.now);
    TB_CHECK_EQ_U(fake.event_count, 0);
}

int main(void) {
    test_initial_state_and_all_selects();
    test_all_pins_latches_and_pulls();
    test_unchanged_gpio_has_no_observation();
    test_input_drive_release_and_output_latch();
    test_pull_on_driven_input_only_reports_gpio();
    test_invalid_commands_leave_state_and_result();
    test_init_requires_ports_and_keeps_output_on_error();
    test_two_cores_are_independent();
    test_official_led_blink_command_sequence();
    test_official_pir_reads_then_writes_led();
    return tb_test_result();
}
