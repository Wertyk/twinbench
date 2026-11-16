#include "hostsim.h"
#include "tb_core_fake.h"

static void test_send_capacity_copy_and_wrap(void) {
    tb_hostsim_queues_t queues = {0};
    tb_link_frame_t frame = host_hello(TB_CAP_ALL);
    TB_CHECK_EQ_U(tb_hostsim_send(&queues, &frame), TB_EIO);
    TB_CHECK(!queues.tx_overflow);
    queues.available = true;
    queues.tx_head = TB_HOSTSIM_QUEUE_CAPACITY - 2u;
    for (size_t i = 0; i < TB_HOSTSIM_QUEUE_CAPACITY; ++i) {
        frame.seq = (uint32_t)i;
        TB_CHECK_EQ_U(tb_hostsim_send(&queues, &frame), TB_OK);
    }
    TB_CHECK_EQ_U(tb_hostsim_send(&queues, &frame), TB_EIO);
    TB_CHECK(queues.tx_overflow);
    frame.seq = UINT32_MAX;
    for (size_t i = 0; i < TB_HOSTSIM_QUEUE_CAPACITY; ++i)
        TB_CHECK_EQ_U(queues.tx[(queues.tx_head + i) % TB_HOSTSIM_QUEUE_CAPACITY].seq, i);
    queues.tx_count = 0;
    TB_CHECK_EQ_U(tb_hostsim_send(&queues, &frame), TB_EIO);
    TB_CHECK_EQ_U(queues.tx_count, 0);
}

static void test_stable_due_order_and_capacity(void) {
    tb_hostsim_queues_t queues = {0};
    tb_link_frame_t frame = host_input(20, TB_INPUT_LOW, 10, 300);
    TB_CHECK(tb_hostsim_defer(&queues, &frame));
    frame.seq = 11; frame.t_ns = 200;
    TB_CHECK(tb_hostsim_defer(&queues, &frame));
    frame.seq = 12;
    TB_CHECK(tb_hostsim_defer(&queues, &frame));
    frame.seq = 13; frame.t_ns = 100;
    TB_CHECK(tb_hostsim_defer(&queues, &frame));
    TB_CHECK(!tb_hostsim_due(&queues, 99, &frame));
    const uint32_t expected[] = {13, 11, 12, 10};
    const uint64_t due[] = {100, 200, 200, 300};
    for (size_t i = 0; i < 4u; ++i) {
        TB_CHECK(tb_hostsim_due(&queues, due[i], &frame));
        TB_CHECK_EQ_U(frame.seq, expected[i]);
    }
    TB_CHECK(!tb_hostsim_due(&queues, UINT64_MAX, &frame));
    for (size_t i = 0; i < TB_HOSTSIM_QUEUE_CAPACITY; ++i) {
        frame.seq = (uint32_t)i;
        TB_CHECK(tb_hostsim_defer(&queues, &frame));
    }
    TB_CHECK(!tb_hostsim_defer(&queues, &frame));
    for (size_t i = 0; i < TB_HOSTSIM_QUEUE_CAPACITY; ++i) {
        TB_CHECK(tb_hostsim_due(&queues, UINT64_MAX, &frame));
        TB_CHECK_EQ_U(frame.seq, i);
    }
}

static void test_reset_preserves_core_and_client_events(void) {
    tb_fake_t fake;
    fake_init(&fake);
    fake_connect(&fake, TB_CAP_ALL);
    (void)gpio_u8(&fake, TB_GPIO_PUD, 20, TB_PULL_UP);
    tb_event_registration_t registration = {5, 77, TB_EDGE_BOTH};
    TB_CHECK_EQ_U(tb_event_add(fake.core, 20, &registration), TB_OK);
    tb_hostsim_queues_t queues = {.available = true};
    tb_link_frame_t frame = host_input(20, TB_INPUT_LOW, 11, 2000);
    TB_CHECK(tb_hostsim_defer(&queues, &frame));
    TB_CHECK_EQ_U(tb_hostsim_send(&queues, &frame), TB_OK);
    tb_event_t event = {.token = 99};
    TB_CHECK_EQ_U(tb_hostsim_event(&queues, &event), TB_OK);
    tb_hostsim_disconnect(&queues, fake.core);
    TB_CHECK(!queues.available);
    TB_CHECK_EQ_U(queues.tx_count, 0);
    TB_CHECK_EQ_U(queues.deferred_count, 0);
    TB_CHECK_EQ_U(queues.event_count, 1);
    TB_CHECK_EQ_U(queues.events[queues.event_head].token, 99);
    TB_CHECK_EQ_U(gpio_u8(&fake, TB_GPIO_READ, 20, 0), 1);
    TB_CHECK_EQ_U(tb_event_add(fake.core, 20, &registration), TB_EBUSY);
}

static void test_event_overflow_is_visible(void) {
    tb_hostsim_queues_t queues = {0};
    tb_event_t event = {.token = 123};
    for (size_t i = 0; i < TB_HOSTSIM_QUEUE_CAPACITY; ++i)
        TB_CHECK_EQ_U(tb_hostsim_event(&queues, &event), TB_OK);
    TB_CHECK_EQ_U(tb_hostsim_event(&queues, &event), TB_EIO);
    TB_CHECK(queues.event_overflow);
}

static tb_status_t execute(tb_fake_t *fake, const char *text, uint64_t *value) {
    char line[TB_HOSTSIM_LINE_CAPACITY];
    (void)snprintf(line, sizeof(line), "%s", text);
    bool quit = false;
    return tb_hostsim_command(fake->core, line, 123456, value, &quit);
}

static void test_command_adapter_validation(void) {
    tb_fake_t fake;
    fake_init(&fake);
    uint64_t value;
    TB_CHECK_EQ_U(execute(&fake, "SELECT 16 1", &value), TB_OK);
    TB_CHECK_EQ_U(execute(&fake, "GET_SELECT 16", &value), TB_OK);
    TB_CHECK_EQ_U(value, TB_SELECT_OUTPUT);
    TB_CHECK_EQ_U(execute(&fake, "WRITE 16 1", &value), TB_OK);
    TB_CHECK_EQ_U(execute(&fake, "READ 16", &value), TB_OK);
    TB_CHECK_EQ_U(value, 1);
    TB_CHECK_EQ_U(execute(&fake, "EVENT 20 4294967295 18446744073709551615 3", &value), TB_OK);
    TB_CHECK_EQ_U(execute(&fake, "REMOVE 20 1", &value), TB_ENOENT);
    TB_CHECK_EQ_U(execute(&fake, "REMOVE_OWNER 4294967295", &value), TB_OK);
    TB_CHECK_EQ_U(execute(&fake, "EVENT 20 1 0 3", &value), TB_OK);
    TB_CHECK_EQ_U(execute(&fake, "REMOVE 20 1", &value), TB_OK);
    TB_CHECK_EQ_U(execute(&fake, "PWM_SETUP 16 1024 50 1", &value), TB_OK);
    TB_CHECK_EQ_U(execute(&fake, "PWM_DUTY 16 512", &value), TB_OK);
    TB_CHECK_EQ_U(execute(&fake, "NOW", &value), TB_OK);
    TB_CHECK_EQ_U(value, 123456);
    const char *invalid[] = {"", "WRITE", "WRITE 16 -1", "READ 256", "READ 28", "READ 1 2",
        "WRITE 1 2", "SELECT 1 256", "PUD 1 3", "READ +1", "READ 1x", "READ 0x10",
        "EVENT 20 4294967296 0 3", "EVENT 20 1 18446744073709551616 3", "EVENT 20 1 0 4",
        "PWM_SETUP 1 65536 50 1", "PWM_SETUP 1 1024 4294967296 1", "PWM_DUTY 1 65536",
        "READ 1 2 3 4 5 6", "UNKNOWN 1"};
    for (size_t i = 0; i < sizeof(invalid) / sizeof(invalid[0]); ++i)
        TB_CHECK_EQ_U(execute(&fake, invalid[i], &value), TB_EINVAL);
}

static void test_i2c_command_adapter(void) {
    tb_fake_t fake;
    fake_init(&fake);
    uint64_t value = 123;
    TB_CHECK_EQ_U(execute(&fake, "I2C_SEND 1 68 1 1000000 24fF", &value), TB_EIO);
    TB_CHECK_EQ_U(value, 0);
    fake_connect(&fake, TB_CAP_ALL);
    fake.frame_count = 0;
    const char *invalid[] = {"I2C_OTHER 1 68 1 1000 00", "I2C_SEND", "I2C_RECV 1 68 1 1000",
        "I2C_SEND 256 68 1 1000 00", "I2C_SEND 1 128 1 1000 00", "I2C_SEND 1 68 2 1000 00",
        "I2C_SEND 1 68 256 1000 00", "I2C_SEND 1 68 1 0 00", "I2C_SEND 1 68 1 -1 00",
        "I2C_SEND 1 68 1 18446744073709551616 00", "I2C_SEND 1 68 1 18446744073709551615 00",
        "I2C_SEND 1 68 1 1000 0", "I2C_SEND 1 68 1 1000 0x", "I2C_SEND 1 68 1 1000 00 extra",
        "I2C_RECV 1 68 1 1000 0", "I2C_RECV 1 68 1 1000 513", "I2C_RECV 1 68 1 1000 65536",
        "I2C_SENDRECV 1 68 1 1000 1 00 extra", "I2C_SENDRECV 1 68 1 1000 1",
        "I2C_RECV 1 68 1 +1 1", "I2C_RECV 1 68 1 1x 1"};
    for (size_t i = 0; i < sizeof(invalid) / sizeof(invalid[0]); ++i) {
        TB_CHECK_EQ_U(execute(&fake, invalid[i], &value), TB_EINVAL);
        TB_CHECK_EQ_U(value, 0);
    }
    TB_CHECK_EQ_U(fake.frame_count, 0);
    TB_CHECK_EQ_U(execute(&fake, "I2C_SEND 1 68 1 1000000 24fF", &value), TB_OK);
    TB_CHECK_EQ_U(value, fake.frames[0].seq);
    TB_CHECK_EQ_U(fake.frames[0].payload.i2c_req.write_len, 2);
    TB_CHECK_EQ_U(fake.frames[0].payload.i2c_req.data[0], 0x24);
    TB_CHECK_EQ_U(fake.frames[0].payload.i2c_req.data[1], 0xff);
    TB_CHECK_EQ_U(execute(&fake, "I2C_RECV 1 68 1 1000000 6", &value), TB_OK);
    TB_CHECK_EQ_U(fake.frames[1].payload.i2c_req.write_len, 0);
    TB_CHECK_EQ_U(fake.frames[1].payload.i2c_req.read_len, 6);
    char line[TB_HOSTSIM_LINE_CAPACITY];
    const char *prefix = "I2C_SENDRECV 255 127 0 1000000 512 ";
    size_t length = strlen(prefix);
    memcpy(line, prefix, length);
    memset(line + length, 'a', TB_I2C_MAX_DATA * 2u);
    line[length + TB_I2C_MAX_DATA * 2u] = '\0';
    TB_CHECK_EQ_U(execute(&fake, line, &value), TB_OK);
    const tb_i2c_request_t *req = &fake.frames[2].payload.i2c_req;
    TB_CHECK_EQ_U(req->bus, 255);
    TB_CHECK_EQ_U(req->address, 127);
    TB_CHECK_EQ_U(req->stop, 0);
    TB_CHECK_EQ_U(req->write_len, 512);
    TB_CHECK_EQ_U(req->read_len, 512);
    TB_CHECK_EQ_U(req->data[511], 0xaa);
    uint64_t deadline = 0;
    TB_CHECK_EQ_U(tb_i2c_next_deadline(fake.core, &deadline), TB_OK);
    TB_CHECK_EQ_U(deadline, 123456 + 1000000);
    line[length + TB_I2C_MAX_DATA * 2u] = 'a';
    line[length + TB_I2C_MAX_DATA * 2u + 1u] = 'a';
    line[length + TB_I2C_MAX_DATA * 2u + 2u] = '\0';
    TB_CHECK_EQ_U(execute(&fake, line, &value), TB_EINVAL);
}

static uint64_t fixed_now(void *context) { (void)context; return 1000; }
static void test_last_observation_loss_poison_session(void) {
    tb_hostsim_queues_t queues = {0};
    tb_core_storage_t storage;
    tb_core_t *core = NULL;
    tb_ports_t ports = {&queues, fixed_now, tb_hostsim_event, tb_hostsim_send};
    TB_CHECK_EQ_U(tb_core_init(&storage, &ports, &core), TB_OK);
    tb_gpio_command_t command = {.kind = TB_GPIO_SET_SELECT, .pin = 16,
                                 .argument.select = TB_SELECT_OUTPUT};
    tb_gpio_result_t result = {0};
    TB_CHECK_EQ_U(tb_gpio_execute(core, &command, &result), TB_OK);
    TB_CHECK_EQ_U(tb_link_dropped(core), 1);
    TB_CHECK(!queues.tx_overflow);
    queues.available = true;
    tb_link_frame_t frame = host_hello(TB_CAP_ALL);
    TB_CHECK_EQ_U(tb_link_receive(core, &frame), TB_OK);
    while (queues.tx_count < TB_HOSTSIM_QUEUE_CAPACITY)
        TB_CHECK_EQ_U(tb_hostsim_send(&queues, &frame), TB_OK);
    command.kind = TB_GPIO_WRITE;
    command.argument.level = 1;
    TB_CHECK_EQ_U(tb_gpio_execute(core, &command, &result), TB_OK);
    TB_CHECK(queues.tx_overflow);
    TB_CHECK_EQ_U(tb_link_dropped(core), 2);
    uint32_t first_rejected = queues.tx_failed_seq;
    /* Even freeing space cannot revive the failed session or admit a sync reply. */
    queues.tx_count = 0;
    frame.type = TB_LINK_TIME_SYNC;
    frame.payload.time_sync = (tb_link_time_sync_t){TB_SYNC_REQUEST, 100};
    TB_CHECK_EQ_U(tb_link_receive(core, &frame), TB_OK);
    TB_CHECK_EQ_U(tb_pwm_setup(core, 16, TB_PWM_RANGE, 50, TB_PWM_MODE_MS), TB_OK);
    TB_CHECK_EQ_U(tb_pwm_duty(core, 16, 512), TB_OK);
    TB_CHECK_EQ_U(tb_link_dropped(core), 5);
    TB_CHECK_EQ_U(queues.tx_failed_seq, first_rejected);
    TB_CHECK_EQ_U(queues.tx_count, 0);
    command.kind = TB_GPIO_READ;
    TB_CHECK_EQ_U(tb_gpio_execute(core, &command, &result), TB_OK);
    TB_CHECK_EQ_U(result.value, 1);
    tb_hostsim_disconnect(&queues, core);
    TB_CHECK(!queues.tx_overflow);
    queues.available = true;
    frame = host_hello(TB_CAP_ALL);
    TB_CHECK_EQ_U(tb_link_receive(core, &frame), TB_OK);
    TB_CHECK_EQ_U(queues.tx_count, 30);
    TB_CHECK_EQ_U(queues.tx[17].payload.gpio_out.level, 1);
    TB_CHECK_EQ_U(queues.tx[29].payload.pwm.duty, 512);
}
static void test_maximum_handshake_uses_real_queue(void) {
    tb_hostsim_queues_t queues = {0};
    tb_core_storage_t storage;
    tb_core_t *core = NULL;
    tb_ports_t ports = {&queues, fixed_now, tb_hostsim_event, tb_hostsim_send};
    TB_CHECK_EQ_U(tb_core_init(&storage, &ports, &core), TB_OK);
    for (uint8_t pin = 0; pin < TB_GPIO_COUNT; ++pin)
        TB_CHECK_EQ_U(tb_pwm_setup(core, pin, TB_PWM_RANGE, 50, TB_PWM_MODE_MS), TB_OK);
    queues.available = true;
    tb_link_frame_t hello = host_hello(0);
    TB_CHECK_EQ_U(tb_link_receive(core, &hello), TB_OK);
    TB_CHECK_EQ_U(queues.tx_count, 57);
    TB_CHECK_EQ_U(queues.tx[0].type, TB_LINK_HELLO);
    TB_CHECK_EQ_U(tb_link_dropped(core), TB_GPIO_COUNT);
    for (size_t i = 0; i < 57u; ++i) TB_CHECK_EQ_U(queues.tx[i].seq, queues.tx[0].seq + i);
    for (size_t i = queues.tx_count; i < TB_HOSTSIM_QUEUE_CAPACITY; ++i)
        TB_CHECK_EQ_U(tb_hostsim_send(&queues, &hello), TB_OK);
    tb_gpio_command_t write = {.kind = TB_GPIO_WRITE, .pin = 16, .argument.level = 1};
    tb_gpio_result_t result = {0};
    TB_CHECK_EQ_U(tb_gpio_execute(core, &write, &result), TB_OK);
    /* Zero negotiated capabilities suppress this observation without loss. */
    TB_CHECK_EQ_U(tb_link_dropped(core), TB_GPIO_COUNT);
    tb_hostsim_disconnect(&queues, core);
    queues.available = true;
    hello.payload.hello.capabilities = TB_CAP_ALL;
    TB_CHECK_EQ_U(tb_link_receive(core, &hello), TB_OK);
    TB_CHECK_EQ_U(queues.tx_count, 57);
    TB_CHECK_EQ_U(queues.tx[0].seq, 57);
    for (size_t i = queues.tx_count; i < TB_HOSTSIM_QUEUE_CAPACITY; ++i)
        TB_CHECK_EQ_U(tb_hostsim_send(&queues, &hello), TB_OK);
    write.argument.level = 0;
    TB_CHECK_EQ_U(tb_gpio_execute(core, &write, &result), TB_OK);
    TB_CHECK_EQ_U(tb_link_dropped(core), TB_GPIO_COUNT + 1u);
    write.kind = TB_GPIO_READ;
    TB_CHECK_EQ_U(tb_gpio_execute(core, &write, &result), TB_OK);
    TB_CHECK_EQ_U(result.value, 0);
    tb_hostsim_disconnect(&queues, core);
    queues.available = true;
    TB_CHECK_EQ_U(tb_link_receive(core, &hello), TB_OK);
    TB_CHECK_EQ_U(queues.tx[0].seq, 115);
    TB_CHECK_EQ_U(queues.tx[17].payload.gpio_out.level, 0);
}

int main(void) {
    test_send_capacity_copy_and_wrap();
    test_stable_due_order_and_capacity();
    test_reset_preserves_core_and_client_events();
    test_event_overflow_is_visible();
    test_command_adapter_validation();
    test_i2c_command_adapter();
    test_maximum_handshake_uses_real_queue();
    test_last_observation_loss_poison_session();
    return tb_test_result();
}
