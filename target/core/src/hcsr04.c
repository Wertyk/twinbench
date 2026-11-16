#include "tb_core_internal.h"

static void apply_phys(tb_core_t *core, uint64_t now) {
    size_t due = 0;
    while (due < core->phys_count && core->phys[due].t_ns <= now) {
        const tb_phys_update_t *update = &core->phys[due++];
        core->sensors[update->sensor].distance_mm = update->distance_mm;
    }
    if (due == 0u) return;
    core->phys_count -= due;
    for (size_t i = 0; i < core->phys_count; ++i) core->phys[i] = core->phys[i + due];
}

tb_status_t tb_hcsr04_configure(tb_core_t *core, uint8_t trigger, uint8_t echo) {
    if (core == NULL || trigger >= TB_GPIO_COUNT || echo >= TB_GPIO_COUNT || trigger == echo)
        return TB_EINVAL;
    if (core->connected) return TB_EBUSY;
    for (size_t i = 0; i < core->sensor_count; ++i) {
        const tb_hcsr04_t *sensor = &core->sensors[i];
        if (sensor->trigger == trigger || sensor->echo == echo ||
            sensor->trigger == echo || sensor->echo == trigger) return TB_EBUSY;
    }
    if (core->sensor_count == TB_HCSR04_MAX_SENSORS) return TB_ENOSPC;
    core->sensors[core->sensor_count++] = (tb_hcsr04_t){.trigger = trigger, .echo = echo};
    return TB_OK;
}

tb_status_t tb_hcsr04_receive(tb_core_t *core, const tb_link_frame_t *frame) {
    size_t sensor = 0;
    while (sensor < core->sensor_count && core->sensors[sensor].trigger != frame->payload.phys.pin)
        ++sensor;
    if (sensor == core->sensor_count) return TB_ENOTSUP;
    uint64_t now = core->ports.now_ns(core->ports.context);
    apply_phys(core, now);
    if (frame->t_ns <= now) {
        core->sensors[sensor].distance_mm = frame->payload.phys.value;
        return TB_OK;
    }
    if (core->phys_count == TB_HCSR04_MAX_PENDING_PHYS) return TB_ENOSPC;
    size_t at = core->phys_count++;
    while (at > 0u && core->phys[at - 1u].t_ns > frame->t_ns) {
        core->phys[at] = core->phys[at - 1u];
        --at;
    }
    core->phys[at] = (tb_phys_update_t){frame->t_ns, frame->payload.phys.value, (uint8_t)sensor};
    return TB_OK;
}

void tb_hcsr04_observe(tb_core_t *core, uint8_t pin, uint8_t before, uint8_t after,
                       uint64_t now) {
    if (before == after) return;
    apply_phys(core, now);
    for (size_t i = 0; i < core->sensor_count; ++i) {
        tb_hcsr04_t *sensor = &core->sensors[i];
        if (sensor->trigger != pin) continue;
        if (after == TB_INPUT_HIGH) {
            sensor->high = true;
            sensor->high_ns = now;
            continue;
        }
        bool valid = sensor->high && now >= sensor->high_ns &&
                     now - sensor->high_ns >= UINT64_C(10000);
        sensor->high = false;
        if (!valid || sensor->phase != 0u) continue;
        uint32_t distance = sensor->distance_mm;
        uint64_t width = distance >= 20u && distance <= 4000u ?
            ((uint64_t)distance * UINT64_C(2000000) + 171u) / 343u : UINT64_C(38000000);
        if (now > UINT64_MAX - TB_HCSR04_RISE_DELAY_NS - width) continue;
        sensor->rise_ns = now + TB_HCSR04_RISE_DELAY_NS;
        sensor->width_ns = width;
        sensor->phase = 1;
    }
}

tb_status_t tb_hcsr04_next_deadline(const tb_core_t *core, uint64_t *deadline_ns) {
    if (core == NULL || deadline_ns == NULL) return TB_EINVAL;
    bool found = core->phys_count != 0u;
    uint64_t earliest = found ? core->phys[0].t_ns : UINT64_MAX;
    for (size_t i = 0; i < core->sensor_count; ++i) {
        const tb_hcsr04_t *sensor = &core->sensors[i];
        if (sensor->phase == 0u) continue;
        uint64_t next = sensor->phase == 1u ? sensor->rise_ns : sensor->fall_ns;
        if (!found || next < earliest) earliest = next;
        found = true;
    }
    if (!found) return TB_ENOENT;
    *deadline_ns = earliest;
    return TB_OK;
}

tb_status_t tb_hcsr04_next_fall(const tb_core_t *core, uint64_t *deadline_ns) {
    if (core == NULL || deadline_ns == NULL) return TB_EINVAL;
    bool found = false;
    uint64_t earliest = UINT64_MAX;
    for (size_t i = 0; i < core->sensor_count; ++i) {
        const tb_hcsr04_t *sensor = &core->sensors[i];
        if (sensor->phase != 2u) continue;
        if (!found || sensor->fall_ns < earliest) earliest = sensor->fall_ns;
        found = true;
    }
    if (!found) return TB_ENOENT;
    *deadline_ns = earliest;
    return TB_OK;
}

void tb_hcsr04_expire(tb_core_t *core) {
    if (core == NULL) return;
    uint64_t now = core->ports.now_ns(core->ports.context);
    apply_phys(core, now);
    for (;;) {
        size_t selected = core->sensor_count;
        uint64_t earliest = UINT64_MAX;
        for (size_t i = 0; i < core->sensor_count; ++i) {
            const tb_hcsr04_t *sensor = &core->sensors[i];
            if (sensor->phase == 0u) continue;
            uint64_t next = sensor->phase == 1u ? sensor->rise_ns : sensor->fall_ns;
            if (next <= now && (selected == core->sensor_count || next < earliest)) {
                selected = i;
                earliest = next;
            }
        }
        if (selected == core->sensor_count) return;
        tb_hcsr04_t *sensor = &core->sensors[selected];
        uint8_t level = sensor->phase == 1u ? TB_INPUT_HIGH : TB_INPUT_LOW;
        if (sensor->phase == 1u) {
            if (now > UINT64_MAX - sensor->width_ns) {
                sensor->phase = 0;
                continue;
            }
            /* Preserve the latched pulse width even when the rise is late. */
            sensor->fall_ns = now + sensor->width_ns;
            sensor->phase = 2;
        } else {
            sensor->phase = 0;
        }
        (void)tb_gpio_input(core, sensor->echo, level, now);
    }
}

void tb_hcsr04_reset(tb_core_t *core) {
    core->phys_count = 0;
    for (size_t i = 0; i < core->sensor_count; ++i) {
        tb_hcsr04_t *sensor = &core->sensors[i];
        sensor->distance_mm = 0;
        sensor->phase = 0;
        sensor->high = false;
    }
}
