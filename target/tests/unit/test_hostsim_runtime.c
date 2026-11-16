#include "hostsim.h"

static tb_status_t overflow_i2c_send(void *context, const tb_link_frame_t *frame);
#define tb_hostsim_send overflow_i2c_send
#define main tb_hostsim_entry
#include "../../hostsim/main.c"
#undef main
#undef tb_hostsim_send
#include "tb_test.h"

static bool force_i2c_overflow;

static tb_status_t overflow_i2c_send(void *context, const tb_link_frame_t *frame) {
    tb_hostsim_queues_t *queues = context;
    if (force_i2c_overflow && frame->type == TB_LINK_I2C_XFER_REQ) {
        /* Prime the real queue at the I2C enqueue boundary, independent of TCP buffering. */
        while (queues->tx_count < TB_HOSTSIM_QUEUE_CAPACITY) {
            tb_status_t status = tb_hostsim_send(context, frame);
            if (status != TB_OK) return status;
        }
    }
    return tb_hostsim_send(context, frame);
}

static uint64_t fixed_now(void *context) { (void)context; return 100; }

static uint32_t gpio(runtime_t *runtime, tb_gpio_command_kind_t kind, uint8_t pin, uint8_t value) {
    tb_gpio_command_t command = {.kind = kind, .pin = pin, .argument.level = value};
    tb_gpio_result_t result = {0};
    TB_CHECK_EQ_U(tb_gpio_execute(runtime->core, &command, &result), TB_OK);
    return result.value;
}

static tb_link_frame_t input(uint32_t seq, uint8_t level) {
    tb_link_frame_t frame = {.version = TB_LINK_VERSION, .type = TB_LINK_GPIO_IN, .seq = seq, .t_ns = 200,
                            .payload.gpio_in = {20, level}};
    return frame;
}

static void setup(runtime_t *runtime) {
    runtime->socket_fd = -1;
    tb_ports_t ports = {runtime, fixed_now, port_event, port_send};
    TB_CHECK_EQ_U(tb_core_init(&runtime->storage, &ports, &runtime->core), TB_OK);
    runtime->queues.available = true;
    tb_link_frame_t hello = {.version = TB_LINK_VERSION, .type = TB_LINK_HELLO,
                            .payload.hello = {TB_ROLE_HOST, TB_GPIO_COUNT, TB_PWM_RANGE, TB_CAP_ALL}};
    TB_CHECK_EQ_U(receive_frame(runtime, &hello), 0);
    (void)gpio(runtime, TB_GPIO_SET_SELECT, 16, TB_SELECT_OUTPUT);
    (void)gpio(runtime, TB_GPIO_PUD, 20, TB_PULL_UP);
    tb_event_registration_t registration = {7, 99, TB_EDGE_BOTH};
    TB_CHECK_EQ_U(tb_event_add(runtime->core, 20, &registration), TB_OK);
    tb_link_frame_t low = input(10, TB_INPUT_LOW);
    TB_CHECK_EQ_U(receive_frame(runtime, &low), 0);
    TB_CHECK_EQ_U(runtime->queues.event_count, 1);
    /* The client consumed the falling edge and the transport drained earlier TX. */
    runtime->queues.event_count = 0;
    runtime->queues.event_head = 0;
    runtime->queues.tx_count = 0;
    runtime->queues.tx_head = 0;
    for (size_t i = 0; i < TB_HOSTSIM_QUEUE_CAPACITY / 2u; ++i)
        (void)gpio(runtime, TB_GPIO_PUD, 1, i % 2u == 0 ? TB_PULL_UP : TB_PULL_DOWN);
    TB_CHECK_EQ_U(runtime->queues.tx_count, TB_HOSTSIM_QUEUE_CAPACITY);
    TB_CHECK(!runtime->queues.tx_overflow);
}

static void test_overflow_stops_existing_and_new_inputs(void) {
    runtime_t runtime = {0};
    setup(&runtime);
    tb_link_frame_t high = input(11, TB_INPUT_HIGH);
    TB_CHECK(tb_hostsim_defer(&runtime.queues, &high));
    (void)gpio(&runtime, TB_GPIO_WRITE, 16, 1);
    TB_CHECK(runtime.queues.tx_overflow);
    TB_CHECK_EQ_U(apply_due(&runtime, 200), EXIT_IO);
    TB_CHECK_EQ_U(runtime.queues.deferred_count, 1);
    TB_CHECK_EQ_U(receive_frame(&runtime, &high), EXIT_IO);
    TB_CHECK_EQ_U(gpio(&runtime, TB_GPIO_READ, 20, 0), 0);
    TB_CHECK_EQ_U(runtime.queues.event_count, 0);
    disconnect_link(&runtime);
    TB_CHECK_EQ_U(gpio(&runtime, TB_GPIO_READ, 20, 0), 1);
    TB_CHECK_EQ_U(runtime.queues.event_count, 0);
    TB_CHECK(strcmp(runtime.output, "EVENT 7 99 20 1 1 100\n") == 0);
}

static void test_overflow_inside_due_loop_stops_next_input(void) {
    runtime_t runtime = {0};
    setup(&runtime);
    tb_link_frame_t high = input(11, TB_INPUT_HIGH), low = input(12, TB_INPUT_LOW);
    TB_CHECK(tb_hostsim_defer(&runtime.queues, &high));
    TB_CHECK(tb_hostsim_defer(&runtime.queues, &low));
    uint32_t dropped = tb_link_dropped(runtime.core);
    TB_CHECK_EQ_U(apply_due(&runtime, 200), EXIT_IO);
    TB_CHECK(runtime.queues.tx_overflow);
    TB_CHECK_EQ_U(tb_link_dropped(runtime.core), dropped + 1u);
    TB_CHECK_EQ_U(runtime.queues.deferred_count, 1);
    TB_CHECK_EQ_U(runtime.queues.deferred[0].seq, low.seq);
    TB_CHECK_EQ_U(receive_frame(&runtime, &low), EXIT_IO);
    TB_CHECK_EQ_U(gpio(&runtime, TB_GPIO_READ, 20, 0), 1);
    TB_CHECK_EQ_U(runtime.queues.event_count, 1);
    TB_CHECK_EQ_U(runtime.queues.events[runtime.queues.event_head].edge, TB_EDGE_RISING);
}

static void test_quit_does_not_hide_overflow(void) {
    runtime_t runtime = {0};
    setup(&runtime);
    (void)gpio(&runtime, TB_GPIO_WRITE, 16, 1);
    runtime.quit = true;
    options_t options = {.timeout_ns = UINT64_C(3000000000)};
    TB_CHECK_EQ_U(run(&runtime, &options), EXIT_IO);
    disconnect_link(&runtime);
    TB_CHECK(!runtime.queues.tx_overflow);
}

static void test_disconnect_preserves_ready_i2c_results(void) {
    for (uint8_t status = TB_I2C_OK; status <= TB_I2C_TIMEOUT; ++status) {
        runtime_t runtime = {.socket_fd = -1};
        tb_ports_t ports = {&runtime, fixed_now, port_event, port_send};
        TB_CHECK_EQ_U(tb_core_init(&runtime.storage, &ports, &runtime.core), TB_OK);
        runtime.queues.available = true;
        tb_link_frame_t hello = {.version = TB_LINK_VERSION, .type = TB_LINK_HELLO,
                                .payload.hello = {TB_ROLE_HOST, TB_GPIO_COUNT, TB_PWM_RANGE, TB_CAP_ALL}};
        TB_CHECK_EQ_U(receive_frame(&runtime, &hello), 0);
        tb_i2c_request_t request = {.bus = 1, .address = 68, .stop = 1, .read_len = 1};
        uint32_t seq[2] = {0};
        for (size_t i = 0; i < 2u; ++i) {
            TB_CHECK_EQ_U(tb_i2c_begin(runtime.core, &request, 200, &seq[i]), TB_OK);
            runtime.i2c_clients[i].seq = seq[i];
            runtime.i2c_clients[i].occupied = true;
        }
        tb_i2c_response_t response = {.status = status};
        if (status == TB_I2C_OK) { response.read_len = 1; response.data[0] = 0xab; }
        TB_CHECK_EQ_U(tb_i2c_complete(runtime.core, seq[0], &response), TB_OK);
        disconnect_link(&runtime);
        char expected[256];
        (void)snprintf(expected, sizeof(expected),
                       "I2C_RESULT %" PRIu32 " %u %u %s\nI2C_ABANDONED %" PRIu32 " verdict=INCONCLUSIVE\n",
                       seq[0], (unsigned)status, (unsigned)response.read_len,
                       status == TB_I2C_OK ? "ab" : "-", seq[1]);
        TB_CHECK(strcmp(runtime.output, expected) == 0);
        TB_CHECK(runtime.i2c_abandoned);
        for (size_t i = 0; i < 2u; ++i) {
            TB_CHECK(!runtime.i2c_clients[i].occupied);
            TB_CHECK_EQ_U(tb_i2c_take(runtime.core, seq[i], &response), TB_ENOENT);
        }
        TB_CHECK_EQ_U(runtime.queues.tx_count, 0);
        size_t output_size = runtime.output_size;
        disconnect_link(&runtime);
        TB_CHECK_EQ_U(runtime.output_size, output_size);
    }
}

int main(int argc, char **argv) {
    if (argc > 1 && strcmp(argv[1], "--host") == 0) {
        force_i2c_overflow = true;
        return tb_hostsim_entry(argc, argv);
    }
    if (argc == 2 && strcmp(argv[1], "quit") == 0) test_quit_does_not_hide_overflow();
    else {
        test_overflow_stops_existing_and_new_inputs();
        test_overflow_inside_due_loop_stops_next_input();
        test_disconnect_preserves_ready_i2c_results();
    }
    return tb_test_result();
}
