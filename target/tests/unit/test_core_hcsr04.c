#include "tb_core_fake.h"
#include <stdbool.h>

static void setup(tb_fake_t *fake) {
    fake_init(fake);
    TB_CHECK_EQ_U(tb_hcsr04_configure(fake->core, 13, 25), TB_OK);
    fake_connect(fake, TB_CAP_ALL);
    TB_CHECK_EQ_U(fake->frames[0].payload.hello.capabilities, TB_CAP_ALL);
    (void)gpio_u8(fake, TB_GPIO_SET_SELECT, 13, TB_SELECT_OUTPUT);
    tb_event_registration_t registration = {7, 99, TB_EDGE_BOTH};
    TB_CHECK_EQ_U(tb_event_add(fake->core, 25, &registration), TB_OK);
    fake->frame_count = 0;
}

static tb_status_t distance(tb_fake_t *fake, uint8_t trigger, uint32_t mm, uint64_t t_ns) {
    tb_link_frame_t frame = {.version = TB_LINK_VERSION, .type = TB_LINK_PHYS,
                             .seq = 912, .t_ns = t_ns,
                             .payload.phys = {trigger, TB_PHYS_DISTANCE_MM, mm}};
    return tb_link_receive(fake->core, &frame);
}

static uint64_t next(tb_fake_t *fake) {
    uint64_t value = 0;
    size_t calls = fake->now_calls;
    TB_CHECK_EQ_U(tb_hcsr04_next_deadline(fake->core, &value), TB_OK);
    TB_CHECK_EQ_U(fake->now_calls, calls);
    return value;
}

static uint64_t next_fall(tb_fake_t *fake) {
    uint64_t value = 0;
    size_t calls = fake->now_calls;
    TB_CHECK_EQ_U(tb_hcsr04_next_fall(fake->core, &value), TB_OK);
    TB_CHECK_EQ_U(fake->now_calls, calls);
    return value;
}

static void no_fall(tb_fake_t *fake) {
    uint64_t value = 654;
    size_t calls = fake->now_calls;
    TB_CHECK_EQ_U(tb_hcsr04_next_fall(fake->core, &value), TB_ENOENT);
    TB_CHECK_EQ_U(value, 654);
    TB_CHECK_EQ_U(fake->now_calls, calls);
}

static void empty(tb_fake_t *fake) {
    uint64_t value = 654;
    size_t calls = fake->now_calls;
    TB_CHECK_EQ_U(tb_hcsr04_next_deadline(fake->core, &value), TB_ENOENT);
    TB_CHECK_EQ_U(value, 654);
    TB_CHECK_EQ_U(fake->now_calls, calls);
}

static uint64_t trigger(tb_fake_t *fake) {
    (void)gpio_u8(fake, TB_GPIO_WRITE, 13, 1);
    fake->now += 10000;
    (void)gpio_u8(fake, TB_GPIO_WRITE, 13, 0);
    fake->frame_count = 0;
    return fake->now;
}

static void edge(tb_fake_t *fake, uint8_t level, uint64_t actual, size_t index) {
    expect_notice(&fake->frames[index], 25, level, actual, 0);
    TB_CHECK_EQ_U(gpio_u8(fake, TB_GPIO_READ, 25, 0), level);
    TB_CHECK_EQ_U(fake->events[index].pin, 25);
    TB_CHECK_EQ_U(fake->events[index].owner, 7);
    TB_CHECK_EQ_U(fake->events[index].token, 99);
    TB_CHECK_EQ_U(fake->events[index].level, level);
    TB_CHECK_EQ_U(fake->events[index].edge, level == 1u ? TB_EDGE_RISING : TB_EDGE_FALLING);
    TB_CHECK_EQ_U(fake->events[index].t_ns, actual);
}

static void negotiation(void) {
    tb_fake_t fake;
    fake_init(&fake);
    TB_CHECK_EQ_U(tb_hcsr04_configure(fake.core, 13, 25), TB_OK);
    TB_CHECK_EQ_U(distance(&fake, 13, 100, 0), TB_EPROTO);
    fake_connect(&fake, TB_CAP_GPIO);
    TB_CHECK_EQ_U(fake.frames[0].payload.hello.capabilities, TB_CAP_ALL);
    TB_CHECK_EQ_U(distance(&fake, 13, 100, 0), TB_EPROTO);
    tb_link_session_reset(fake.core);
    fake_connect(&fake, TB_CAP_ALL);
    TB_CHECK_EQ_U(distance(&fake, 13, 100, 0), TB_OK);
    TB_CHECK_EQ_U(distance(&fake, 12, 100, 0), TB_ENOTSUP);
    tb_link_frame_t frame = {.version = TB_LINK_VERSION, .type = TB_LINK_PHYS,
                             .payload.phys = {13, 2, 100}};
    TB_CHECK_EQ_U(tb_link_receive(fake.core, &frame), TB_EPROTO);
    frame.payload.phys.kind = 0;
    TB_CHECK_EQ_U(tb_link_receive(fake.core, &frame), TB_EPROTO);
    frame.payload.phys = (tb_link_phys_t){28, TB_PHYS_DISTANCE_MM, 100};
    TB_CHECK_EQ_U(tb_link_receive(fake.core, &frame), TB_EPROTO);
    frame.type = TB_LINK_TIME_SYNC;
    frame.payload.time_sync = (tb_link_time_sync_t){TB_SYNC_REQUEST, 123};
    TB_CHECK_EQ_U(tb_link_receive(fake.core, &frame), TB_OK);
}

static void configuration(void) {
    tb_fake_t fake;
    fake_init(&fake);
    TB_CHECK_EQ_U(tb_hcsr04_configure(NULL, 13, 25), TB_EINVAL);
    TB_CHECK_EQ_U(tb_hcsr04_configure(fake.core, 28, 25), TB_EINVAL);
    TB_CHECK_EQ_U(tb_hcsr04_configure(fake.core, 13, 28), TB_EINVAL);
    TB_CHECK_EQ_U(tb_hcsr04_configure(fake.core, 13, 13), TB_EINVAL);
    TB_CHECK_EQ_U(tb_hcsr04_configure(fake.core, 13, 25), TB_OK);
    TB_CHECK_EQ_U(tb_hcsr04_configure(fake.core, 13, 24), TB_EBUSY);
    TB_CHECK_EQ_U(tb_hcsr04_configure(fake.core, 12, 25), TB_EBUSY);
    TB_CHECK_EQ_U(tb_hcsr04_configure(fake.core, 25, 12), TB_EBUSY);
    TB_CHECK_EQ_U(tb_hcsr04_configure(fake.core, 12, 13), TB_EBUSY);
    for (uint8_t i = 1; i < TB_HCSR04_MAX_SENSORS; ++i)
        TB_CHECK_EQ_U(tb_hcsr04_configure(fake.core, (uint8_t)(i * 2u), (uint8_t)(i * 2u + 1u)), TB_OK);
    TB_CHECK_EQ_U(tb_hcsr04_configure(fake.core, 10, 11), TB_ENOSPC);
    fake_connect(&fake, TB_CAP_ALL);
    TB_CHECK_EQ_U(tb_hcsr04_configure(fake.core, 10, 11), TB_EBUSY);
    uint64_t value = 77;
    TB_CHECK_EQ_U(tb_hcsr04_next_deadline(NULL, &value), TB_EINVAL);
    TB_CHECK_EQ_U(tb_hcsr04_next_deadline(fake.core, NULL), TB_EINVAL);
    TB_CHECK_EQ_U(tb_hcsr04_next_fall(NULL, &value), TB_EINVAL);
    TB_CHECK_EQ_U(tb_hcsr04_next_fall(fake.core, NULL), TB_EINVAL);
    TB_CHECK_EQ_U(value, 77);
    no_fall(&fake);
    tb_hcsr04_expire(NULL);
    empty(&fake);
}

static void timing(uint32_t mm, uint64_t width) {
    tb_fake_t fake;
    setup(&fake);
    TB_CHECK_EQ_U(distance(&fake, 13, mm, 0), TB_OK);
    uint64_t start = trigger(&fake);
    uint64_t rise = start + TB_HCSR04_RISE_DELAY_NS;
    TB_CHECK_EQ_U(next(&fake), rise);
    no_fall(&fake);
    fake.now = rise - 1u;
    tb_hcsr04_expire(fake.core);
    TB_CHECK_EQ_U(fake.frame_count, 0);
    TB_CHECK_EQ_U(fake.event_count, 0);
    TB_CHECK_EQ_U(gpio_u8(&fake, TB_GPIO_READ, 25, 0), 0);
    fake.now = rise;
    tb_hcsr04_expire(fake.core);
    TB_CHECK_EQ_U(fake.frame_count, 1);
    TB_CHECK_EQ_U(fake.event_count, 1);
    edge(&fake, 1, rise, 0);
    TB_CHECK_EQ_U(next(&fake), rise + width);
    TB_CHECK_EQ_U(next_fall(&fake), rise + width);
    fake.now = rise + width - 1u;
    tb_hcsr04_expire(fake.core);
    TB_CHECK_EQ_U(fake.frame_count, 1);
    fake.now += 1u;
    tb_hcsr04_expire(fake.core);
    TB_CHECK_EQ_U(fake.frame_count, 2);
    TB_CHECK_EQ_U(fake.event_count, 2);
    edge(&fake, 0, fake.now, 1);
    no_fall(&fake);
    TB_CHECK_EQ_U(fake.frames[1].seq, fake.frames[0].seq + 1u);
    tb_hcsr04_expire(fake.core);
    TB_CHECK_EQ_U(fake.frame_count, 2);
    empty(&fake);
}

static void no_distance(void) {
    tb_fake_t fake;
    setup(&fake);
    uint64_t start = trigger(&fake);
    fake.now = next(&fake);
    tb_hcsr04_expire(fake.core);
    TB_CHECK_EQ_U(next(&fake), start + TB_HCSR04_RISE_DELAY_NS + 38000000);
    fake.now = next(&fake);
    tb_hcsr04_expire(fake.core);
    TB_CHECK_EQ_U(fake.frame_count, 2);
    edge(&fake, 0, fake.now, 1);
    empty(&fake);
}

static void repeat(bool after_rise) {
    tb_fake_t fake;
    setup(&fake);
    TB_CHECK_EQ_U(distance(&fake, 13, 343, 0), TB_OK);
    uint64_t start = trigger(&fake);
    uint64_t rise = start + TB_HCSR04_RISE_DELAY_NS;
    if (after_rise) {
        fake.now = rise;
        tb_hcsr04_expire(fake.core);
    }
    fake.now += 20000;
    (void)trigger(&fake);
    TB_CHECK_EQ_U(next(&fake), after_rise ? rise + 2000000 : rise);
    if (!after_rise) {
        fake.now = rise;
        tb_hcsr04_expire(fake.core);
    }
    fake.now = rise + 2000000;
    tb_hcsr04_expire(fake.core);
    empty(&fake);
    TB_CHECK_EQ_U(fake.event_count, 2);
}

static void short_trigger(void) {
    tb_fake_t fake;
    setup(&fake);
    (void)gpio_u8(&fake, TB_GPIO_WRITE, 13, 0);
    empty(&fake);
    (void)gpio_u8(&fake, TB_GPIO_WRITE, 13, 1);
    fake.now += 9999;
    (void)gpio_u8(&fake, TB_GPIO_WRITE, 13, 0);
    empty(&fake);
    (void)trigger(&fake);
    (void)next(&fake);
}

static void late(void) {
    tb_fake_t fake;
    setup(&fake);
    TB_CHECK_EQ_U(distance(&fake, 13, 343, 0), TB_OK);
    uint64_t start = trigger(&fake);
    fake.now = start + TB_HCSR04_RISE_DELAY_NS + 25;
    tb_hcsr04_expire(fake.core);
    edge(&fake, 1, fake.now, 0);
    TB_CHECK_EQ_U(next(&fake), fake.now + 2000000);
    TB_CHECK_EQ_U(next_fall(&fake), fake.now + 2000000);
    fake.now = next(&fake) + 100;
    tb_hcsr04_expire(fake.core);
    edge(&fake, 0, fake.now, 1);
    fake.frame_count = fake.event_count = 0;
    start = trigger(&fake);
    fake.now = start + 10000000;
    tb_hcsr04_expire(fake.core);
    TB_CHECK_EQ_U(fake.frame_count, 1);
    edge(&fake, 1, fake.now, 0);
    TB_CHECK_EQ_U(next(&fake), fake.now + 2000000);
    tb_hcsr04_expire(fake.core);
    TB_CHECK_EQ_U(fake.frame_count, 1);
    fake.now = next(&fake);
    tb_hcsr04_expire(fake.core);
    edge(&fake, 0, fake.now, 1);
    TB_CHECK_EQ_U(fake.frames[1].t_ns - fake.frames[0].t_ns, 2000000);
}

static void late_width(void) {
    const uint32_t distances[] = {20, 343, 4000};
    const uint64_t widths[] = {116618, 2000000, 23323615};
    const uint64_t delays[] = {0, 25, 10000000, 1000000000};
    for (size_t d = 0; d < 3u; ++d) {
        for (size_t l = 0; l < 4u; ++l) {
            tb_fake_t fake;
            setup(&fake);
            TB_CHECK_EQ_U(distance(&fake, 13, distances[d], 0), TB_OK);
            uint64_t start = trigger(&fake);
            /* Changes before and after the actual rise cannot change this pulse. */
            TB_CHECK_EQ_U(distance(&fake, 13, 1000, 0), TB_OK);
            fake.now = start + TB_HCSR04_RISE_DELAY_NS + delays[l];
            tb_hcsr04_expire(fake.core);
            TB_CHECK_EQ_U(fake.frame_count, 1);
            uint64_t rise = fake.frames[0].t_ns;
            TB_CHECK_EQ_U(next(&fake), rise + widths[d]);
            TB_CHECK_EQ_U(distance(&fake, 13, 2500, 0), TB_OK);
            tb_hcsr04_expire(fake.core);
            TB_CHECK_EQ_U(fake.frame_count, 1);
            fake.now = rise + widths[d] - 1u;
            tb_hcsr04_expire(fake.core);
            TB_CHECK_EQ_U(fake.frame_count, 1);
            fake.now += 1u + delays[l];
            tb_hcsr04_expire(fake.core);
            TB_CHECK_EQ_U(fake.frame_count, 2);
            TB_CHECK(fake.frames[1].t_ns > rise);
            TB_CHECK(fake.frames[1].t_ns - rise >= widths[d]);
            edge(&fake, 0, fake.now, 1);
            empty(&fake);
        }
    }
}

static void fault(tb_fake_t *fake, uint8_t pin, uint8_t kind) {
    tb_link_frame_t frame = {.version = TB_LINK_VERSION, .type = TB_LINK_FAULT, .t_ns = UINT64_MAX,
                             .payload.fault = {TB_FAULT_GPIO, pin, 0, kind}};
    TB_CHECK_EQ_U(tb_link_receive(fake->core, &frame), TB_OK);
}

static void echo_fault(uint8_t kind, bool clear_high) {
    tb_fake_t fake;
    setup(&fake);
    TB_CHECK_EQ_U(distance(&fake, 13, 343, 0), TB_OK);
    fault(&fake, 25, kind);
    fake.frame_count = fake.event_count = 0;
    (void)trigger(&fake);
    fake.now = next(&fake);
    tb_hcsr04_expire(fake.core);
    TB_CHECK_EQ_U(fake.frame_count, 0);
    TB_CHECK_EQ_U(fake.event_count, 0);
    TB_CHECK_EQ_U(gpio_u8(&fake, TB_GPIO_READ, 25, 0), kind == TB_FAULT_STUCK_HIGH ? 1 : 0);
    if (!clear_high) {
        fake.now = next(&fake);
        tb_hcsr04_expire(fake.core);
        TB_CHECK_EQ_U(fake.frame_count, 0);
        TB_CHECK_EQ_U(fake.event_count, 0);
    }
    fake.now += 123;
    fault(&fake, 25, TB_FAULT_CLEAR);
    expect_notice(&fake.frames[0], 25, clear_high ? 1 : 0, fake.now, 0);
    TB_CHECK_EQ_U(gpio_u8(&fake, TB_GPIO_READ, 25, 0), clear_high ? 1 : 0);
    TB_CHECK_EQ_U(fake.event_count, (kind == TB_FAULT_STUCK_HIGH) == clear_high ? 0 : 1);
    if (clear_high) {
        fake.frame_count = 0;
        fake.now = next(&fake);
        tb_hcsr04_expire(fake.core);
        expect_notice(&fake.frames[0], 25, 0, fake.now, 0);
    }
    empty(&fake);
}

static void trigger_fault(void) {
    tb_fake_t fake;
    setup(&fake);
    fault(&fake, 13, TB_FAULT_STUCK_LOW);
    (void)trigger(&fake);
    empty(&fake);
    fault(&fake, 13, TB_FAULT_CLEAR);
    (void)gpio_u8(&fake, TB_GPIO_WRITE, 13, 1);
    fake.now += 10000;
    fault(&fake, 13, TB_FAULT_DISCONNECT);
    TB_CHECK_EQ_U(next(&fake), fake.now + TB_HCSR04_RISE_DELAY_NS);
}

static void reset(bool after_rise) {
    tb_fake_t fake;
    setup(&fake);
    TB_CHECK_EQ_U(distance(&fake, 13, 343, 0), TB_OK);
    (void)trigger(&fake);
    if (after_rise) {
        fake.now = next(&fake);
        tb_hcsr04_expire(fake.core);
    }
    TB_CHECK_EQ_U(distance(&fake, 13, 1000, fake.now + 1000000), TB_OK);
    tb_link_session_reset(fake.core);
    empty(&fake);
    no_fall(&fake);
    fake.frame_count = fake.event_count = 0;
    fake.now += 100000000;
    tb_hcsr04_expire(fake.core);
    TB_CHECK_EQ_U(fake.frame_count, 0);
    TB_CHECK_EQ_U(fake.event_count, 0);
    fake_connect(&fake, TB_CAP_ALL);
    TB_CHECK_EQ_U(gpio_u8(&fake, TB_GPIO_READ, 25, 0), 0);
    uint64_t start = trigger(&fake);
    fake.now = next(&fake);
    tb_hcsr04_expire(fake.core);
    TB_CHECK_EQ_U(next(&fake), start + TB_HCSR04_RISE_DELAY_NS + 38000000);
}

static void phys_time(void) {
    tb_fake_t fake;
    setup(&fake);
    TB_CHECK_EQ_U(distance(&fake, 13, 343, 0), TB_OK);
    TB_CHECK_EQ_U(distance(&fake, 13, 1000, 100000), TB_OK);
    TB_CHECK_EQ_U(distance(&fake, 13, 20, 50000), TB_OK);
    TB_CHECK_EQ_U(distance(&fake, 13, 4000, 100000), TB_OK);
    TB_CHECK_EQ_U(next(&fake), 50000);
    fake.now = 49999;
    tb_hcsr04_expire(fake.core);
    TB_CHECK_EQ_U(next(&fake), 50000);
    fake.now = 100000;
    tb_hcsr04_expire(fake.core);
    empty(&fake);
    TB_CHECK_EQ_U(distance(&fake, 13, 343, 1), TB_OK);
    uint64_t start = trigger(&fake);
    TB_CHECK_EQ_U(distance(&fake, 13, 20, fake.now), TB_OK);
    fake.now = next(&fake);
    tb_hcsr04_expire(fake.core);
    TB_CHECK_EQ_U(next(&fake), start + TB_HCSR04_RISE_DELAY_NS + 2000000);
    fake.now = next(&fake);
    tb_hcsr04_expire(fake.core);
    start = trigger(&fake);
    fake.now = next(&fake);
    tb_hcsr04_expire(fake.core);
    TB_CHECK_EQ_U(next(&fake), start + TB_HCSR04_RISE_DELAY_NS + 116618);
}

static void phys_queue(void) {
    tb_fake_t fake;
    setup(&fake);
    for (size_t i = 0; i < TB_HCSR04_MAX_PENDING_PHYS; ++i)
        TB_CHECK_EQ_U(distance(&fake, 13, 343, 100000), TB_OK);
    TB_CHECK_EQ_U(distance(&fake, 13, 20, 100000), TB_ENOSPC);
    fake.now = 100000;
    uint64_t start = trigger(&fake);
    fake.now = next(&fake);
    tb_hcsr04_expire(fake.core);
    TB_CHECK_EQ_U(next(&fake), start + TB_HCSR04_RISE_DELAY_NS + 2000000);
}

static void future_phys(bool equal_times) {
    tb_fake_t fake;
    setup(&fake);
    TB_CHECK_EQ_U(distance(&fake, 13, 343, 0), TB_OK);
    TB_CHECK_EQ_U(distance(&fake, 13, 4000, 100000), TB_OK);
    if (equal_times) {
        TB_CHECK_EQ_U(distance(&fake, 13, 20, 100000), TB_OK);
        TB_CHECK_EQ_U(distance(&fake, 13, 343, 100000), TB_OK);
    }
    fake.now = 40000;
    uint64_t start = trigger(&fake);
    TB_CHECK_EQ_U(next(&fake), 100000);
    fake.now = 99999;
    tb_hcsr04_expire(fake.core);
    TB_CHECK_EQ_U(next(&fake), 100000);
    fake.now = 100000;
    tb_hcsr04_expire(fake.core);
    TB_CHECK_EQ_U(next(&fake), start + TB_HCSR04_RISE_DELAY_NS);
    fake.now = next(&fake);
    tb_hcsr04_expire(fake.core);
    TB_CHECK_EQ_U(next(&fake), start + TB_HCSR04_RISE_DELAY_NS + 2000000);
    fake.now = next(&fake);
    tb_hcsr04_expire(fake.core);
    start = trigger(&fake);
    fake.now = next(&fake);
    tb_hcsr04_expire(fake.core);
    TB_CHECK_EQ_U(next(&fake), start + TB_HCSR04_RISE_DELAY_NS + (equal_times ? 2000000u : 23323615u));
}

static void multiple(void) {
    tb_fake_t fake;
    fake_init(&fake);
    TB_CHECK_EQ_U(tb_hcsr04_configure(fake.core, 13, 25), TB_OK);
    TB_CHECK_EQ_U(tb_hcsr04_configure(fake.core, 12, 24), TB_OK);
    fake_connect(&fake, TB_CAP_ALL);
    (void)gpio_u8(&fake, TB_GPIO_SET_SELECT, 13, TB_SELECT_OUTPUT);
    (void)gpio_u8(&fake, TB_GPIO_SET_SELECT, 12, TB_SELECT_OUTPUT);
    TB_CHECK_EQ_U(distance(&fake, 13, 343, 0), TB_OK);
    TB_CHECK_EQ_U(distance(&fake, 12, 20, 0), TB_OK);
    (void)gpio_u8(&fake, TB_GPIO_WRITE, 12, 1);
    (void)trigger(&fake);
    (void)gpio_u8(&fake, TB_GPIO_WRITE, 12, 0);
    fake.frame_count = 0;
    no_fall(&fake);
    fake.now += TB_HCSR04_RISE_DELAY_NS + 3000000;
    tb_hcsr04_expire(fake.core);
    TB_CHECK_EQ_U(fake.frame_count, 2);
    expect_notice(&fake.frames[0], 25, 1, fake.now, 0);
    expect_notice(&fake.frames[1], 24, 1, fake.now, 0);
    uint64_t actual_rise = fake.now;
    TB_CHECK_EQ_U(next(&fake), actual_rise + 116618);
    TB_CHECK_EQ_U(next_fall(&fake), actual_rise + 116618);
    fake.now = next(&fake);
    tb_hcsr04_expire(fake.core);
    expect_notice(&fake.frames[2], 24, 0, fake.now, 0);
    TB_CHECK_EQ_U(next(&fake), actual_rise + 2000000);
    TB_CHECK_EQ_U(next_fall(&fake), actual_rise + 2000000);
    fake.now = next(&fake);
    tb_hcsr04_expire(fake.core);
    expect_notice(&fake.frames[3], 25, 0, fake.now, 0);
    no_fall(&fake);
    empty(&fake);
}

static void overflow(void) {
    tb_fake_t fake;
    setup(&fake);
    fake.now = UINT64_MAX - 10000;
    (void)trigger(&fake);
    empty(&fake);
    setup(&fake);
    TB_CHECK_EQ_U(distance(&fake, 13, 20, 0), TB_OK);
    (void)trigger(&fake);
    fake.now = UINT64_MAX - 116617;
    tb_hcsr04_expire(fake.core);
    TB_CHECK_EQ_U(fake.frame_count, 0);
    TB_CHECK_EQ_U(fake.event_count, 0);
    empty(&fake);
    /* A fall exactly at UINT64_MAX remains representable. */
    setup(&fake);
    TB_CHECK_EQ_U(distance(&fake, 13, 20, 0), TB_OK);
    (void)trigger(&fake);
    fake.now = UINT64_MAX - 116618;
    tb_hcsr04_expire(fake.core);
    TB_CHECK_EQ_U(next(&fake), UINT64_MAX);
    TB_CHECK_EQ_U(next_fall(&fake), UINT64_MAX);
    fake.now = UINT64_MAX;
    tb_hcsr04_expire(fake.core);
    TB_CHECK_EQ_U(fake.frame_count, 2);
    TB_CHECK_EQ_U(fake.frames[1].t_ns - fake.frames[0].t_ns, 116618);
    empty(&fake);
}

static void deadline_kinds(void) {
    tb_fake_t rising, falling;
    setup(&falling);
    falling.now = 1000000;
    TB_CHECK_EQ_U(distance(&falling, 13, 343, 0), TB_OK);
    (void)trigger(&falling);
    falling.now = next(&falling);
    tb_hcsr04_expire(falling.core);
    uint64_t fall = next(&falling);
    setup(&rising);
    rising.now = fall - TB_HCSR04_RISE_DELAY_NS - 10000u;
    (void)trigger(&rising);
    TB_CHECK_EQ_U(next(&rising), fall);
    TB_CHECK_EQ_U(rising.event_count, 0);
    TB_CHECK_EQ_U(falling.event_count, 1);
    no_fall(&rising);
    TB_CHECK_EQ_U(next_fall(&falling), fall);
    /* Effective GPIO level and earlier PHYS are not the pulse phase. */
    fault(&falling, 25, TB_FAULT_STUCK_LOW);
    TB_CHECK_EQ_U(gpio_u8(&falling, TB_GPIO_READ, 25, 0), 0);
    TB_CHECK_EQ_U(next_fall(&falling), fall);
    TB_CHECK_EQ_U(distance(&falling, 13, 1000, fall - 1000u), TB_OK);
    TB_CHECK_EQ_U(next(&falling), fall - 1000u);
    TB_CHECK_EQ_U(next_fall(&falling), fall);
    tb_link_session_reset(falling.core);
    no_fall(&falling);

}

static void failed_ports(void) {
    tb_fake_t fake;
    setup(&fake);
    (void)trigger(&fake);
    fake.event_status = fake.send_status = TB_EIO;
    uint32_t dropped = tb_link_dropped(fake.core);
    fake.now = next(&fake);
    tb_hcsr04_expire(fake.core);
    edge(&fake, 1, fake.now, 0);
    fake.now = next(&fake);
    tb_hcsr04_expire(fake.core);
    edge(&fake, 0, fake.now, 1);
    TB_CHECK_EQ_U(tb_link_dropped(fake.core), dropped + 2u);
    empty(&fake);
}

int main(int argc, char **argv) {
    if (argc != 2) return 2;
    const char *name = argv[1];
    /* Integer expectations invert the official sample's 0.0343 cm/us / 2,
     * rounded to nanoseconds; delay/range/timeout follow the cited datasheets. */
    if (strcmp(name, "negotiation") == 0) negotiation();
    else if (strcmp(name, "configuration") == 0) { configuration(); deadline_kinds(); }
    else if (strcmp(name, "min") == 0) timing(20, 116618);
    else if (strcmp(name, "343mm") == 0) timing(343, 2000000);
    else if (strcmp(name, "1000mm") == 0) timing(1000, 5830904);
    else if (strcmp(name, "max") == 0) timing(4000, 23323615);
    else if (strcmp(name, "missing") == 0) no_distance();
    else if (strcmp(name, "zero") == 0) timing(0, 38000000);
    else if (strcmp(name, "below") == 0) timing(19, 38000000);
    else if (strcmp(name, "above") == 0) timing(4001, 38000000);
    else if (strcmp(name, "u32max") == 0) timing(UINT32_MAX, 38000000);
    else if (strcmp(name, "repeat_before") == 0) repeat(false);
    else if (strcmp(name, "repeat_during") == 0) repeat(true);
    else if (strcmp(name, "short") == 0) short_trigger();
    else if (strcmp(name, "late") == 0) { late(); late_width(); }
    else if (strcmp(name, "fault_low") == 0) echo_fault(TB_FAULT_STUCK_LOW, true);
    else if (strcmp(name, "fault_high") == 0) echo_fault(TB_FAULT_STUCK_HIGH, true);
    else if (strcmp(name, "fault_disconnect") == 0) echo_fault(TB_FAULT_DISCONNECT, true);
    else if (strcmp(name, "retained_low") == 0) echo_fault(TB_FAULT_STUCK_LOW, false);
    else if (strcmp(name, "retained_high") == 0) echo_fault(TB_FAULT_STUCK_HIGH, false);
    else if (strcmp(name, "retained_disconnect") == 0) echo_fault(TB_FAULT_DISCONNECT, false);
    else if (strcmp(name, "trigger_fault") == 0) trigger_fault();
    else if (strcmp(name, "reset_before") == 0) reset(false);
    else if (strcmp(name, "reset_during") == 0) reset(true);
    else if (strcmp(name, "phys_time") == 0) phys_time();
    else if (strcmp(name, "phys_queue") == 0) phys_queue();
    else if (strcmp(name, "phys_future") == 0) future_phys(false);
    else if (strcmp(name, "phys_equal") == 0) future_phys(true);
    else if (strcmp(name, "multiple") == 0) multiple();
    else if (strcmp(name, "overflow") == 0) overflow();
    else if (strcmp(name, "ports") == 0) failed_ports();
    else return 2;
    return tb_test_result();
}
