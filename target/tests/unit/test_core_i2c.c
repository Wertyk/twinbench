#include "../../core/src/tb_core_internal.h"
#include "tb_core_fake.h"

static void setup(tb_fake_t *fake) {
    fake_init(fake);
    fake_connect(fake, TB_CAP_ALL);
    fake->frame_count = 0;
}

static tb_i2c_request_t request(uint16_t write_len, uint16_t read_len) {
    tb_i2c_request_t result = {.bus = 1, .address = 0x44, .stop = 1,
                              .write_len = write_len, .read_len = read_len};
    for (size_t i = 0; i < TB_I2C_MAX_DATA; ++i) result.data[i] = (uint8_t)i;
    return result;
}

static uint32_t begin(tb_fake_t *fake, uint16_t write_len, uint16_t read_len, uint64_t deadline) {
    tb_i2c_request_t req = request(write_len, read_len);
    uint32_t seq = UINT32_MAX;
    TB_CHECK_EQ_U(tb_i2c_begin(fake->core, &req, deadline, &seq), TB_OK);
    return seq;
}

static tb_status_t receive(tb_fake_t *fake, uint32_t seq, const tb_i2c_response_t *response) {
    tb_link_frame_t frame = {.version = TB_LINK_VERSION, .type = TB_LINK_I2C_XFER_RESP,
                             .seq = seq, .t_ns = UINT64_MAX};
    frame.payload.i2c_resp = *response;
    return tb_link_receive(fake->core, &frame);
}

static void expect_timeout(tb_fake_t *fake, uint32_t seq) {
    tb_i2c_response_t response = {.status = 255, .read_len = 255};
    TB_CHECK_EQ_U(tb_i2c_take(fake->core, seq, &response), TB_OK);
    TB_CHECK_EQ_U(response.status, TB_I2C_TIMEOUT);
    TB_CHECK_EQ_U(response.read_len, 0);
    TB_CHECK_EQ_U(tb_i2c_take(fake->core, seq, &response), TB_ENOENT);
}

static void expect_timeout_notice(const tb_link_frame_t *frame, uint32_t seq, uint64_t now) {
    TB_CHECK_EQ_U(frame->type, TB_LINK_NOTICE);
    TB_CHECK_EQ_U(frame->version, TB_LINK_VERSION);
    TB_CHECK_EQ_U(frame->t_ns, now);
    TB_CHECK_EQ_U(frame->payload.notice.kind, TB_NOTICE_I2C_TIMEOUT);
    TB_CHECK_EQ_U(frame->payload.notice.pin, TB_NOTICE_NO_PIN);
    TB_CHECK_EQ_U(frame->payload.notice.level, 0);
    TB_CHECK_EQ_U(frame->payload.notice.related_seq, seq);
}

static void test_request_and_response_boundaries(void) {
    tb_fake_t fake;
    setup(&fake);
    const uint16_t lengths[][2] = {{1, 0}, {0, 1}, {512, 512}};
    for (size_t i = 0; i < 3; ++i) {
        tb_i2c_request_t req = request(lengths[i][0], lengths[i][1]);
        req.bus = UINT8_MAX;
        req.address = 127;
        req.stop = (uint8_t)(i % 2u);
        uint32_t seq = 0, next = fake.core->next_seq;
        TB_CHECK_EQ_U(tb_i2c_begin(fake.core, &req, fake.now + 100, &seq), TB_OK);
        TB_CHECK_EQ_U(seq, next);
        const tb_link_frame_t *frame = &fake.frames[i];
        TB_CHECK_EQ_U(frame->seq, seq);
        TB_CHECK_EQ_U(frame->type, TB_LINK_I2C_XFER_REQ);
        TB_CHECK_EQ_U(frame->t_ns, fake.now);
        TB_CHECK_EQ_U(frame->payload.i2c_req.bus, req.bus);
        TB_CHECK_EQ_U(frame->payload.i2c_req.address, req.address);
        TB_CHECK_EQ_U(frame->payload.i2c_req.stop, req.stop);
        TB_CHECK_EQ_U(frame->payload.i2c_req.write_len, req.write_len);
        TB_CHECK_EQ_U(frame->payload.i2c_req.read_len, req.read_len);
        TB_CHECK(memcmp(frame->payload.i2c_req.data, req.data, req.write_len) == 0);
        tb_i2c_response_t response = {.status = TB_I2C_OK, .read_len = req.read_len};
        for (size_t j = 0; j < response.read_len; ++j) response.data[j] = (uint8_t)(255u - j);
        /* Neither caller-owned phase may be borrowed by the core. */
        memset(&req, 0, sizeof(req));
        TB_CHECK_EQ_U(receive(&fake, seq, &response), TB_OK);
        tb_i2c_response_t expected = response;
        memset(&response, 0, sizeof(response));
        TB_CHECK_EQ_U(tb_i2c_take(fake.core, seq, &response), TB_OK);
        TB_CHECK_EQ_U(response.status, expected.status);
        TB_CHECK_EQ_U(response.read_len, expected.read_len);
        TB_CHECK(memcmp(response.data, expected.data, expected.read_len) == 0);
        TB_CHECK_EQ_U(receive(&fake, seq, &expected), TB_ENOENT);
    }
    TB_CHECK_EQ_U(fake.frame_count, 3);
}

static void test_invalid_requests_leave_outputs_and_counter(void) {
    tb_fake_t fake;
    setup(&fake);
    tb_i2c_request_t invalid[] = {request(0, 0), request(513, 0), request(0, 513),
                                 request(1, 0), request(1, 0)};
    invalid[3].address = 128;
    invalid[4].stop = 2;
    uint32_t seq = 987, next = fake.core->next_seq;
    for (size_t i = 0; i < sizeof(invalid) / sizeof(invalid[0]); ++i)
        TB_CHECK_EQ_U(tb_i2c_begin(fake.core, &invalid[i], fake.now + 1, &seq), TB_EINVAL);
    tb_i2c_request_t req = request(1, 0);
    TB_CHECK_EQ_U(tb_i2c_begin(fake.core, &req, fake.now, &seq), TB_EINVAL);
    TB_CHECK_EQ_U(tb_i2c_begin(fake.core, &req, fake.now - 1u, &seq), TB_EINVAL);
    TB_CHECK_EQ_U(tb_i2c_begin(NULL, &req, UINT64_MAX, &seq), TB_EINVAL);
    TB_CHECK_EQ_U(tb_i2c_begin(fake.core, NULL, UINT64_MAX, &seq), TB_EINVAL);
    TB_CHECK_EQ_U(tb_i2c_begin(fake.core, &req, UINT64_MAX, NULL), TB_EINVAL);
    TB_CHECK_EQ_U(seq, 987);
    TB_CHECK_EQ_U(fake.core->next_seq, next);
    TB_CHECK_EQ_U(fake.frame_count, 0);
    TB_CHECK_EQ_U(tb_link_dropped(fake.core), 0);
}

static void test_capacity_routing_and_completed_slots(void) {
    tb_fake_t fake;
    setup(&fake);
    uint32_t seq[TB_I2C_MAX_PENDING];
    for (size_t i = 0; i < TB_I2C_MAX_PENDING; ++i) seq[i] = begin(&fake, 1, 1, 2000 + i);
    tb_i2c_request_t req = request(1, 1);
    uint32_t untouched = 987, next = fake.core->next_seq;
    TB_CHECK_EQ_U(tb_i2c_begin(fake.core, &req, 3000, &untouched), TB_ENOSPC);
    tb_i2c_response_t response = {.status = TB_I2C_NAK};
    TB_CHECK_EQ_U(receive(&fake, next, &response), TB_ENOENT);
    for (size_t i = TB_I2C_MAX_PENDING; i-- > 0;) {
        response = (tb_i2c_response_t){.status = TB_I2C_OK, .read_len = 1, .data = {(uint8_t)i}};
        TB_CHECK_EQ_U(receive(&fake, seq[i], &response), TB_OK);
        TB_CHECK_EQ_U(receive(&fake, seq[i], &response), TB_ENOENT);
    }
    TB_CHECK_EQ_U(tb_i2c_begin(fake.core, &req, 3000, &untouched), TB_ENOSPC);
    TB_CHECK_EQ_U(untouched, 987);
    TB_CHECK_EQ_U(fake.core->next_seq, next);
    TB_CHECK_EQ_U(fake.frame_count, TB_I2C_MAX_PENDING);
    for (size_t i = 0; i < TB_I2C_MAX_PENDING; ++i) {
        TB_CHECK_EQ_U(tb_i2c_take(fake.core, seq[i], &response), TB_OK);
        TB_CHECK_EQ_U(response.status, TB_I2C_OK);
        TB_CHECK_EQ_U(response.read_len, 1);
        TB_CHECK_EQ_U(response.data[0], i);
    }
    TB_CHECK_EQ_U(begin(&fake, 1, 1, 3000), next);
}

static void test_response_validation_and_error_statuses(void) {
    tb_fake_t fake;
    setup(&fake);
    uint32_t seq = begin(&fake, 0, 2, 2000);
    tb_i2c_response_t invalid[] = {{.status = 3}, {.status = TB_I2C_OK, .read_len = 513},
        {.status = TB_I2C_NAK, .read_len = 1}, {.status = TB_I2C_TIMEOUT, .read_len = 1},
        {.status = TB_I2C_OK, .read_len = 1}, {.status = TB_I2C_OK, .read_len = 3}};
    for (size_t i = 0; i < sizeof(invalid) / sizeof(invalid[0]); ++i) {
        TB_CHECK_EQ_U(tb_i2c_complete(fake.core, seq, &invalid[i]), TB_EPROTO);
        tb_i2c_response_t output;
        memset(&output, 0xa5, sizeof(output));
        tb_i2c_response_t before = output;
        TB_CHECK_EQ_U(tb_i2c_take(fake.core, seq, &output), TB_EAGAIN);
        TB_CHECK(memcmp(&output, &before, sizeof(output)) == 0);
    }
    tb_i2c_response_t response = {.status = TB_I2C_NAK};
    TB_CHECK_EQ_U(tb_i2c_complete(NULL, seq, &response), TB_EINVAL);
    TB_CHECK_EQ_U(tb_i2c_complete(fake.core, seq, NULL), TB_EINVAL);
    for (uint8_t status = TB_I2C_NAK; status <= TB_I2C_TIMEOUT; ++status) {
        response.status = status;
        TB_CHECK_EQ_U(receive(&fake, seq, &response), TB_OK);
        TB_CHECK_EQ_U(tb_i2c_take(fake.core, seq, &response), TB_OK);
        TB_CHECK_EQ_U(response.status, status);
        TB_CHECK_EQ_U(response.read_len, 0);
        seq = begin(&fake, 0, 2, 2000);
    }
    TB_CHECK_EQ_U(fake.frame_count, 3); /* Remote TIMEOUT does not emit a local NOTICE. */
}

static void test_expire_and_next_deadline(void) {
    tb_fake_t fake;
    setup(&fake);
    uint64_t deadline = 765;
    size_t now_calls = fake.now_calls;
    TB_CHECK_EQ_U(tb_i2c_next_deadline(fake.core, &deadline), TB_ENOENT);
    TB_CHECK_EQ_U(deadline, 765);
    TB_CHECK_EQ_U(fake.now_calls, now_calls);
    uint32_t later = begin(&fake, 1, 0, UINT64_MAX);
    uint32_t first = begin(&fake, 1, 0, 1100);
    uint32_t tied = begin(&fake, 1, 0, 1100);
    now_calls = fake.now_calls;
    TB_CHECK_EQ_U(tb_i2c_next_deadline(fake.core, &deadline), TB_OK);
    TB_CHECK_EQ_U(deadline, 1100);
    TB_CHECK_EQ_U(fake.now_calls, now_calls);
    fake.now = 1099;
    tb_i2c_expire(fake.core);
    TB_CHECK_EQ_U(fake.frame_count, 3);
    fake.now = 1100;
    tb_i2c_expire(fake.core);
    TB_CHECK_EQ_U(fake.frame_count, 5);
    expect_timeout_notice(&fake.frames[3], first, fake.now);
    expect_timeout_notice(&fake.frames[4], tied, fake.now);
    TB_CHECK_EQ_U(fake.frames[3].seq, tied + 1u);
    TB_CHECK_EQ_U(fake.frames[4].seq, tied + 2u);
    tb_i2c_expire(fake.core);
    TB_CHECK_EQ_U(fake.frame_count, 5);
    TB_CHECK_EQ_U(tb_i2c_next_deadline(fake.core, &deadline), TB_OK);
    TB_CHECK_EQ_U(deadline, UINT64_MAX);
    tb_i2c_response_t response = {.status = TB_I2C_OK};
    TB_CHECK_EQ_U(receive(&fake, first, &response), TB_ENOENT);
    expect_timeout(&fake, first);
    expect_timeout(&fake, tied);
    fake.now = UINT64_MAX;
    tb_i2c_expire(fake.core);
    expect_timeout_notice(&fake.frames[5], later, fake.now);
    expect_timeout(&fake, later);
    TB_CHECK_EQ_U(tb_i2c_next_deadline(fake.core, &deadline), TB_ENOENT);
    TB_CHECK_EQ_U(fake.frame_count, 6);
}

static void test_response_arrival_uses_target_deadline(void) {
    for (uint64_t now = 1099; now <= 1101; ++now) {
        tb_fake_t fake;
        setup(&fake);
        uint32_t seq = begin(&fake, 0, 1, 1100);
        tb_i2c_response_t response = {.status = TB_I2C_OK, .read_len = 1, .data = {42}};
        fake.now = now;
        TB_CHECK_EQ_U(receive(&fake, seq, &response), TB_OK);
        TB_CHECK_EQ_U(tb_i2c_take(fake.core, seq, &response), TB_OK);
        TB_CHECK_EQ_U(response.status, now < 1100 ? TB_I2C_OK : TB_I2C_TIMEOUT);
        TB_CHECK_EQ_U(response.read_len, now < 1100 ? 1 : 0);
        if (now < 1100) TB_CHECK_EQ_U(response.data[0], 42);
        else expect_timeout_notice(&fake.frames[1], seq, now);
        TB_CHECK_EQ_U(fake.frame_count, now < 1100 ? 1 : 2);
        tb_i2c_expire(fake.core);
        TB_CHECK_EQ_U(receive(&fake, seq, &response), TB_ENOENT);
    }
}

static void test_cancel_and_late_responses_keep_session(void) {
    tb_fake_t fake;
    setup(&fake);
    tb_i2c_response_t response = {.status = TB_I2C_OK};
    uint32_t first = begin(&fake, 1, 0, 1100);
    uint32_t second = begin(&fake, 1, 0, 2000);
    TB_CHECK_EQ_U(tb_i2c_cancel(fake.core, first), TB_OK);
    TB_CHECK_EQ_U(tb_i2c_cancel(fake.core, first), TB_ENOENT);
    TB_CHECK_EQ_U(receive(&fake, first, &response), TB_ENOENT);
    fake.now = 1500;
    tb_i2c_expire(fake.core);
    TB_CHECK_EQ_U(fake.frame_count, 2);
    TB_CHECK_EQ_U(receive(&fake, second, &response), TB_OK);
    TB_CHECK_EQ_U(tb_i2c_cancel(fake.core, second), TB_OK);
    TB_CHECK_EQ_U(tb_i2c_take(fake.core, second, &response), TB_ENOENT);
    TB_CHECK_EQ_U(receive(&fake, second, &response), TB_ENOENT);
    TB_CHECK_EQ_U(fake.frame_count, 2);
    uint32_t third = begin(&fake, 1, 0, 1600);
    fake.now = 1600;
    tb_i2c_expire(fake.core);
    TB_CHECK_EQ_U(receive(&fake, third, &response), TB_ENOENT);
    TB_CHECK_EQ_U(tb_i2c_cancel(fake.core, third), TB_OK);
    tb_link_frame_t sync = {.version = TB_LINK_VERSION, .type = TB_LINK_TIME_SYNC, .seq = 123};
    TB_CHECK_EQ_U(tb_link_receive(fake.core, &sync), TB_OK);
    TB_CHECK_EQ_U(fake.frames[4].type, TB_LINK_TIME_SYNC);
    TB_CHECK_EQ_U(fake.frames[4].seq, 123);
}

static void test_reset_retains_results_without_notice_or_seq(void) {
    tb_fake_t fake;
    setup(&fake);
    uint32_t pending = begin(&fake, 1, 0, 2000);
    uint32_t completed = begin(&fake, 0, 1, 2000);
    uint32_t canceled = begin(&fake, 1, 0, 2000);
    tb_i2c_response_t response = {.status = TB_I2C_OK, .read_len = 1, .data = {42}};
    TB_CHECK_EQ_U(receive(&fake, completed, &response), TB_OK);
    uint32_t next = fake.core->next_seq, dropped = tb_link_dropped(fake.core);
    tb_link_session_reset(fake.core);
    tb_link_session_reset(fake.core);
    tb_i2c_expire(fake.core);
    TB_CHECK_EQ_U(fake.frame_count, 3);
    TB_CHECK_EQ_U(fake.core->next_seq, next);
    TB_CHECK_EQ_U(tb_link_dropped(fake.core), dropped);
    uint64_t deadline = 999;
    TB_CHECK_EQ_U(tb_i2c_next_deadline(fake.core, &deadline), TB_ENOENT);
    TB_CHECK_EQ_U(deadline, 999);
    TB_CHECK_EQ_U(tb_i2c_cancel(fake.core, canceled), TB_OK);
    fake_connect(&fake, TB_CAP_ALL);
    TB_CHECK_EQ_U(fake.frames[3].seq, next);
    TB_CHECK_EQ_U(tb_i2c_complete(fake.core, pending, &response), TB_ENOENT);
    expect_timeout(&fake, pending);
    TB_CHECK_EQ_U(tb_i2c_take(fake.core, completed, &response), TB_OK);
    TB_CHECK_EQ_U(response.status, TB_I2C_OK);
    TB_CHECK_EQ_U(response.read_len, 1);
    TB_CHECK_EQ_U(response.data[0], 42);
}

static void test_link_failure_keeps_no_slot(void) {
    tb_fake_t fake;
    fake_init(&fake);
    tb_i2c_request_t req = request(1, 0);
    uint32_t seq = 987;
    TB_CHECK_EQ_U(tb_i2c_begin(fake.core, &req, 2000, &seq), TB_EIO);
    TB_CHECK_EQ_U(fake.core->next_seq, 0);
    TB_CHECK_EQ_U(tb_link_dropped(fake.core), 1);
    TB_CHECK_EQ_U(fake.frame_count, 0);
    fake_connect(&fake, TB_CAP_GPIO);
    uint32_t next = fake.core->next_seq;
    TB_CHECK_EQ_U(tb_i2c_begin(fake.core, &req, 2000, &seq), TB_EIO);
    TB_CHECK_EQ_U(fake.core->next_seq, next);
    tb_link_session_reset(fake.core);
    fake_connect(&fake, TB_CAP_ALL);
    fake.frame_count = 0;
    fake.send_status = TB_EIO;
    next = fake.core->next_seq;
    for (size_t i = 0; i < TB_I2C_MAX_PENDING + 1u; ++i)
        TB_CHECK_EQ_U(tb_i2c_begin(fake.core, &req, 2000, &seq), TB_EIO);
    TB_CHECK_EQ_U(seq, 987);
    TB_CHECK_EQ_U(fake.core->next_seq, next + TB_I2C_MAX_PENDING + 1u);
    TB_CHECK_EQ_U(tb_link_dropped(fake.core), TB_I2C_MAX_PENDING + 2u);
    uint64_t deadline = 0;
    TB_CHECK_EQ_U(tb_i2c_next_deadline(fake.core, &deadline), TB_ENOENT);
    fake.send_status = TB_OK;
    for (size_t i = 0; i < TB_I2C_MAX_PENDING; ++i) (void)begin(&fake, 1, 0, 2000);
}

static void test_notice_failure_still_completes(void) {
    tb_fake_t fake;
    setup(&fake);
    uint32_t seq = begin(&fake, 1, 0, 1100);
    uint32_t second = begin(&fake, 1, 0, 1200);
    fake.send_status = TB_EIO;
    fake.now = 1100;
    tb_i2c_expire(fake.core);
    expect_timeout(&fake, seq);
    fake.now = 1200;
    tb_i2c_response_t response = {.status = TB_I2C_OK};
    TB_CHECK_EQ_U(receive(&fake, second, &response), TB_OK);
    expect_timeout(&fake, second);
    TB_CHECK_EQ_U(tb_link_dropped(fake.core), 2);
    TB_CHECK_EQ_U(fake.frames[2].seq, second + 1u);
    TB_CHECK_EQ_U(fake.frames[3].seq, second + 2u);
}

static void test_wrap_collision_pending_and_completed(void) {
    for (unsigned completed = 0; completed <= 1; ++completed) {
        tb_fake_t fake;
        setup(&fake);
        fake.core->next_seq = 0;
        uint32_t seq = begin(&fake, 1, 0, 2000);
        tb_i2c_response_t response = {.status = TB_I2C_OK};
        if (completed != 0u) TB_CHECK_EQ_U(receive(&fake, seq, &response), TB_OK);
        fake.core->next_seq = UINT32_MAX;
        TB_CHECK_EQ_U(tb_gpio_input(fake.core, 0, TB_INPUT_LOW, fake.now), TB_OK);
        TB_CHECK_EQ_U(fake.frames[1].seq, UINT32_MAX);
        TB_CHECK_EQ_U(fake.core->next_seq, seq);
        tb_i2c_request_t req = request(1, 0);
        uint32_t output = 987;
        TB_CHECK_EQ_U(tb_i2c_begin(fake.core, &req, 2000, &output), TB_EBUSY);
        TB_CHECK_EQ_U(output, 987);
        TB_CHECK_EQ_U(fake.core->next_seq, seq);
        TB_CHECK_EQ_U(fake.frame_count, 2);
        TB_CHECK_EQ_U(tb_link_dropped(fake.core), 0);
        if (completed != 0u) TB_CHECK_EQ_U(tb_i2c_take(fake.core, seq, &response), TB_OK);
        else TB_CHECK_EQ_U(tb_i2c_cancel(fake.core, seq), TB_OK);
        TB_CHECK_EQ_U(begin(&fake, 1, 0, 2000), seq);
        TB_CHECK_EQ_U(fake.core->next_seq, 1);
    }
}

static void test_null_and_unknown_outputs(void) {
    tb_fake_t fake;
    setup(&fake);
    tb_i2c_response_t response;
    memset(&response, 0xa5, sizeof(response));
    tb_i2c_response_t before = response;
    uint64_t deadline = 987;
    TB_CHECK_EQ_U(tb_i2c_take(NULL, 0, &response), TB_EINVAL);
    TB_CHECK_EQ_U(tb_i2c_take(fake.core, 0, NULL), TB_EINVAL);
    TB_CHECK_EQ_U(tb_i2c_take(fake.core, 0, &response), TB_ENOENT);
    TB_CHECK(memcmp(&response, &before, sizeof(response)) == 0);
    TB_CHECK_EQ_U(tb_i2c_cancel(NULL, 0), TB_EINVAL);
    TB_CHECK_EQ_U(tb_i2c_cancel(fake.core, 0), TB_ENOENT);
    TB_CHECK_EQ_U(tb_i2c_next_deadline(NULL, &deadline), TB_EINVAL);
    TB_CHECK_EQ_U(tb_i2c_next_deadline(fake.core, NULL), TB_EINVAL);
    TB_CHECK_EQ_U(deadline, 987);
    tb_i2c_expire(NULL);
}

int main(void) {
    test_request_and_response_boundaries();
    test_invalid_requests_leave_outputs_and_counter();
    test_capacity_routing_and_completed_slots();
    test_response_validation_and_error_statuses();
    test_expire_and_next_deadline();
    test_response_arrival_uses_target_deadline();
    test_cancel_and_late_responses_keep_session();
    test_reset_retains_results_without_notice_or_seq();
    test_link_failure_keeps_no_slot();
    test_notice_failure_still_completes();
    test_wrap_collision_pending_and_completed();
    test_null_and_unknown_outputs();
    return tb_test_result();
}
