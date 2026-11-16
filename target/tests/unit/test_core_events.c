#include "tb_core_fake.h"

static void expect_event(const tb_event_t *event, uint32_t owner, uint64_t token,
                         uint8_t pin, uint8_t edge, uint8_t level, uint64_t t_ns) {
    TB_CHECK_EQ_U(event->owner, owner);
    TB_CHECK_EQ_U(event->token, token);
    TB_CHECK_EQ_U(event->pin, pin);
    TB_CHECK_EQ_U(event->edge, edge);
    TB_CHECK_EQ_U(event->level, level);
    TB_CHECK_EQ_U(event->t_ns, t_ns);
}

static void test_one_registration_per_pin_and_remove(void) {
    tb_fake_t fake;
    fake_init(&fake);
    tb_event_registration_t event = {0, UINT64_MAX, TB_EDGE_BOTH};
    for (uint8_t pin = 0; pin < TB_GPIO_COUNT; ++pin) {
        TB_CHECK_EQ_U(tb_event_add(fake.core, pin, &event), TB_OK);
        TB_CHECK_EQ_U(tb_event_add(fake.core, pin, &event), TB_EBUSY);
        event.owner = 1;
        TB_CHECK_EQ_U(tb_event_add(fake.core, pin, &event), TB_EBUSY);
        TB_CHECK_EQ_U(tb_event_remove(fake.core, pin, event.owner), TB_ENOENT);
        TB_CHECK_EQ_U(tb_event_remove(fake.core, pin, 0), TB_OK);
        TB_CHECK_EQ_U(tb_event_remove(fake.core, pin, 0), TB_ENOENT);
        TB_CHECK_EQ_U(tb_event_add(fake.core, pin, &event), TB_OK);
        TB_CHECK_EQ_U(tb_event_remove(fake.core, pin, event.owner), TB_OK);
        event.owner = 0;
    }
    TB_CHECK_EQ_U(fake.event_count, 0);
    TB_CHECK_EQ_U(fake.frame_count, 0);
}

static void test_owner_cleanup_keeps_other_owners(void) {
    tb_fake_t fake;
    fake_init(&fake);
    tb_event_registration_t first = {42, 123, TB_EDGE_BOTH};
    tb_event_registration_t other = {43, 456, TB_EDGE_BOTH};
    for (uint8_t pin = 0; pin < TB_GPIO_COUNT; ++pin)
        TB_CHECK_EQ_U(tb_event_add(fake.core, pin, pin % 2u == 0u ? &first : &other), TB_OK);
    tb_event_remove_owner(fake.core, 100);
    tb_event_remove_owner(fake.core, first.owner);
    for (uint8_t pin = 0; pin < TB_GPIO_COUNT; ++pin) {
        TB_CHECK_EQ_U(tb_event_add(fake.core, pin, &first), pin % 2u == 0u ? TB_OK : TB_EBUSY);
        TB_CHECK_EQ_U(tb_gpio_input(fake.core, pin, TB_INPUT_HIGH, 100), TB_OK);
        const tb_event_registration_t *expected = pin % 2u == 0u ? &first : &other;
        expect_event(&fake.events[pin], expected->owner, expected->token, pin, TB_EDGE_RISING, 1, 100);
    }
    TB_CHECK_EQ_U(fake.event_count, TB_GPIO_COUNT);
}

static void test_edge_filters_and_repeated_levels(void) {
    tb_fake_t fake;
    fake_init(&fake);
    fake_connect(&fake, TB_CAP_ALL);
    for (uint8_t edges = TB_EDGE_RISING; edges <= TB_EDGE_BOTH; ++edges) {
        tb_event_registration_t event = {edges, UINT64_MAX - edges, edges};
        TB_CHECK_EQ_U(tb_event_add(fake.core, edges, &event), TB_OK);
        fake.event_count = 0;
        fake.frame_count = 0;
        tb_link_frame_t frame = host_input(edges, TB_INPUT_HIGH, 88, 1);
        fake.now = 800;
        TB_CHECK_EQ_U(tb_link_receive(fake.core, &frame), TB_OK);
        fake.now = 900;
        TB_CHECK_EQ_U(tb_link_receive(fake.core, &frame), TB_OK);
        fake.now = 1000;
        frame.payload.gpio_in.level = TB_INPUT_LOW;
        TB_CHECK_EQ_U(tb_link_receive(fake.core, &frame), TB_OK);
        TB_CHECK_EQ_U(tb_link_receive(fake.core, &frame), TB_OK);
        size_t count = 0;
        if ((edges & TB_EDGE_RISING) != 0u)
            expect_event(&fake.events[count++], event.owner, event.token, edges, TB_EDGE_RISING, 1, 800);
        if ((edges & TB_EDGE_FALLING) != 0u)
            expect_event(&fake.events[count++], event.owner, event.token, edges, TB_EDGE_FALLING, 0, 1000);
        TB_CHECK_EQ_U(fake.event_count, count);
        TB_CHECK_EQ_U(fake.frame_count, 4);
        expect_notice(&fake.frames[0], edges, 1, 800, 88);
        expect_notice(&fake.frames[1], edges, 1, 900, 88);
        expect_notice(&fake.frames[2], edges, 0, 1000, 88);
        expect_notice(&fake.frames[3], edges, 0, 1000, 88);
    }
}

static void test_no_registration_or_noninput_means_no_event(void) {
    tb_fake_t fake;
    fake_init(&fake);
    tb_event_registration_t event = {1, 2, TB_EDGE_BOTH};
    TB_CHECK_EQ_U(tb_gpio_input(fake.core, 0, TB_INPUT_HIGH, 10), TB_OK);
    TB_CHECK_EQ_U(tb_gpio_input(fake.core, 0, TB_INPUT_LOW, 20), TB_OK);
    TB_CHECK_EQ_U(tb_event_add(fake.core, 0, &event), TB_OK);
    for (uint8_t select = TB_SELECT_OUTPUT; select <= TB_SELECT_ALT5; ++select) {
        (void)gpio_u8(&fake, TB_GPIO_SET_SELECT, 0, select);
        (void)gpio_u8(&fake, TB_GPIO_WRITE, 0, 1);
        (void)gpio_u8(&fake, TB_GPIO_WRITE, 0, 0);
        TB_CHECK_EQ_U(tb_gpio_input(fake.core, 0, TB_INPUT_HIGH, 10), TB_OK);
        TB_CHECK_EQ_U(tb_gpio_input(fake.core, 0, TB_INPUT_LOW, 20), TB_OK);
        TB_CHECK_EQ_U(tb_gpio_input(fake.core, 0, TB_INPUT_RELEASE, 30), TB_OK);
        (void)gpio_u8(&fake, TB_GPIO_PUD, 0, TB_PULL_UP);
        (void)gpio_u8(&fake, TB_GPIO_PUD, 0, TB_PULL_OFF);
    }
    TB_CHECK_EQ_U(fake.event_count, 0);
    (void)gpio_u8(&fake, TB_GPIO_SET_SELECT, 0, TB_SELECT_INPUT);
    TB_CHECK_EQ_U(tb_gpio_input(fake.core, 0, TB_INPUT_HIGH, 40), TB_OK);
    TB_CHECK_EQ_U(fake.event_count, 1);
    TB_CHECK_EQ_U(tb_event_remove(fake.core, 0, event.owner), TB_OK);
    TB_CHECK_EQ_U(tb_gpio_input(fake.core, 0, TB_INPUT_LOW, 50), TB_OK);
    TB_CHECK_EQ_U(fake.event_count, 1);
}

static void test_official_led_button_press_and_release(void) {
    tb_fake_t fake;
    fake_init(&fake);
    fake_connect(&fake, TB_CAP_ALL);
    /* led-button.c initializes GPIO20 INPUT/PUD UP/both edges, then GPIO16 OUTPUT. */
    (void)gpio_u8(&fake, TB_GPIO_SET_SELECT, 20, TB_SELECT_INPUT);
    (void)gpio_u8(&fake, TB_GPIO_PUD, 20, TB_PULL_UP);
    tb_gpio_command_t add = {.kind = TB_GPIO_ADD_EVENT, .pin = 20,
                             .argument.event = {71, UINT64_C(0xfedcba9876543210), TB_EDGE_BOTH}};
    tb_gpio_result_t result = {99};
    TB_CHECK_EQ_U(tb_gpio_execute(fake.core, &add, &result), TB_OK);
    TB_CHECK_EQ_U(result.value, 0);
    TB_CHECK_EQ_U(tb_gpio_execute(fake.core, &add, &result), TB_EBUSY);
    (void)gpio_u8(&fake, TB_GPIO_SET_SELECT, 16, TB_SELECT_OUTPUT);
    (void)gpio_u8(&fake, TB_GPIO_WRITE, 16, 0);
    TB_CHECK_EQ_U(gpio_u8(&fake, TB_GPIO_READ, 20, 0), 1);
    fake.frame_count = 0;
    tb_link_frame_t press = host_input(20, TB_INPUT_LOW, 123, 5);
    fake.now = 1111;
    TB_CHECK_EQ_U(tb_link_receive(fake.core, &press), TB_OK);
    TB_CHECK_EQ_U(gpio_u8(&fake, TB_GPIO_READ, 20, 0), 0);
    expect_event(&fake.events[0], add.argument.event.owner, add.argument.event.token,
                 20, TB_EDGE_FALLING, 0, fake.now);
    expect_notice(&fake.frames[0], 20, 0, fake.now, press.seq);
    tb_link_frame_t release = host_input(20, TB_INPUT_RELEASE, 124, 6);
    fake.now = 2222;
    TB_CHECK_EQ_U(tb_link_receive(fake.core, &release), TB_OK);
    TB_CHECK_EQ_U(gpio_u8(&fake, TB_GPIO_READ, 20, 0), 1);
    expect_event(&fake.events[1], add.argument.event.owner, add.argument.event.token,
                 20, TB_EDGE_RISING, 1, fake.now);
    expect_notice(&fake.frames[1], 20, 1, fake.now, release.seq);
    TB_CHECK_EQ_U(fake.event_count, 2);
    TB_CHECK_EQ_U(fake.frame_count, 2);
}

static void test_pull_changes_emit_edges_and_notices(void) {
    tb_fake_t fake;
    fake_init(&fake);
    fake_connect(&fake, TB_CAP_ALL);
    tb_event_registration_t event = {77, 88, TB_EDGE_BOTH};
    TB_CHECK_EQ_U(tb_event_add(fake.core, 2, &event), TB_OK);
    fake.frame_count = 0;
    fake.now = 10;
    (void)gpio_u8(&fake, TB_GPIO_PUD, 2, TB_PULL_UP);
    expect_event(&fake.events[0], 77, 88, 2, TB_EDGE_RISING, 1, 10);
    expect_notice(&fake.frames[1], 2, 1, 10, 0);
    fake.now = 20;
    (void)gpio_u8(&fake, TB_GPIO_PUD, 2, TB_PULL_DOWN);
    expect_event(&fake.events[1], 77, 88, 2, TB_EDGE_FALLING, 0, 20);
    expect_notice(&fake.frames[3], 2, 0, 20, 0);
    fake.now = 30;
    (void)gpio_u8(&fake, TB_GPIO_PUD, 2, TB_PULL_OFF);
    expect_notice(&fake.frames[5], 2, 0, 30, 0);
    TB_CHECK_EQ_U(fake.event_count, 2);
    TB_CHECK_EQ_U(fake.frame_count, 6);
}

static void test_delivery_errors_never_escape(void) {
    tb_fake_t fake;
    fake_init(&fake);
    fake_connect(&fake, TB_CAP_ALL);
    tb_event_registration_t event = {1, 2, TB_EDGE_BOTH};
    TB_CHECK_EQ_U(tb_event_add(fake.core, 0, &event), TB_OK);
    fake.event_status = TB_EIO;
    (void)gpio_u8(&fake, TB_GPIO_PUD, 0, TB_PULL_UP);
    TB_CHECK_EQ_U(tb_gpio_input(fake.core, 0, TB_INPUT_LOW, 100), TB_OK);
    tb_link_frame_t frame = host_input(0, TB_INPUT_HIGH, 8, 1);
    TB_CHECK_EQ_U(tb_link_receive(fake.core, &frame), TB_OK);
    tb_link_session_reset(fake.core);
    TB_CHECK_EQ_U(gpio_u8(&fake, TB_GPIO_READ, 0, 0), 1);
    /* Drop to pull OFF, then reset a driven HIGH to exercise delivery failure in reset. */
    (void)gpio_u8(&fake, TB_GPIO_PUD, 0, TB_PULL_OFF);
    TB_CHECK_EQ_U(tb_gpio_input(fake.core, 0, TB_INPUT_HIGH, 200), TB_OK);
    tb_link_session_reset(fake.core);
    TB_CHECK_EQ_U(gpio_u8(&fake, TB_GPIO_READ, 0, 0), 0);
    TB_CHECK_EQ_U(fake.event_count, 6);
    TB_CHECK_EQ_U(tb_event_add(fake.core, 0, &event), TB_EBUSY);
}

static void test_invalid_events(void) {
    tb_fake_t fake;
    fake_init(&fake);
    tb_event_registration_t event = {1, 2, TB_EDGE_BOTH};
    TB_CHECK_EQ_U(tb_event_add(NULL, 0, &event), TB_EINVAL);
    TB_CHECK_EQ_U(tb_event_add(fake.core, TB_GPIO_COUNT, &event), TB_EINVAL);
    TB_CHECK_EQ_U(tb_event_add(fake.core, 0, NULL), TB_EINVAL);
    event.edges = 0;
    TB_CHECK_EQ_U(tb_event_add(fake.core, 0, &event), TB_EINVAL);
    event.edges = TB_EDGE_BOTH + 1;
    TB_CHECK_EQ_U(tb_event_add(fake.core, 0, &event), TB_EINVAL);
    TB_CHECK_EQ_U(tb_event_remove(NULL, 0, 1), TB_EINVAL);
    TB_CHECK_EQ_U(tb_event_remove(fake.core, TB_GPIO_COUNT, 1), TB_EINVAL);
    event.edges = TB_EDGE_BOTH;
    TB_CHECK_EQ_U(tb_event_add(fake.core, 0, &event), TB_OK);
}

int main(void) {
    test_one_registration_per_pin_and_remove();
    test_owner_cleanup_keeps_other_owners();
    test_edge_filters_and_repeated_levels();
    test_no_registration_or_noninput_means_no_event();
    test_official_led_button_press_and_release();
    test_pull_changes_emit_edges_and_notices();
    test_delivery_errors_never_escape();
    test_invalid_events();
    return tb_test_result();
}
