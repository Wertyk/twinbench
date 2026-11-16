#ifndef TB_CORE_INTERNAL_H
#define TB_CORE_INTERNAL_H

#include "tb_core.h"

#include <stdbool.h>

typedef struct {
    uint8_t select, latch, pull, input, fault;
    uint8_t pending_input;
    bool driven, registered, pwm_configured, input_pending;
    uint32_t pending_input_seq;
    tb_event_registration_t event;
    tb_pwm_t pwm;
} tb_pin_t;

typedef struct {
    tb_i2c_response_t response;
    uint64_t deadline_ns;
    uint32_t seq;
    uint16_t read_len;
    uint8_t bus, address;
    bool occupied, completed;
} tb_i2c_slot_t;

typedef struct {
    uint64_t high_ns, rise_ns, fall_ns, width_ns;
    uint32_t distance_mm;
    uint8_t trigger, echo, phase;
    bool high;
} tb_hcsr04_t;

typedef struct {
    uint64_t t_ns;
    uint32_t distance_mm;
    uint8_t sensor;
} tb_phys_update_t;

struct tb_core {
    tb_ports_t ports;
    tb_pin_t pins[TB_GPIO_COUNT];
    tb_i2c_slot_t i2c[TB_I2C_MAX_PENDING];
    /* NAK and DISCONNECT have the same effect on subsequent requests. */
    uint8_t i2c_faults[256][16];
    tb_hcsr04_t sensors[TB_HCSR04_MAX_SENSORS];
    tb_phys_update_t phys[TB_HCSR04_MAX_PENDING_PHYS];
    size_t sensor_count, phys_count;
    uint32_t next_seq, dropped, capabilities;
    bool connected;
};

tb_status_t tb_hcsr04_receive(tb_core_t *core, const tb_link_frame_t *frame);
void tb_hcsr04_observe(tb_core_t *core, uint8_t pin, uint8_t before, uint8_t after,
                       uint64_t now);
void tb_hcsr04_reset(tb_core_t *core);

_Static_assert(sizeof(struct tb_core) <= TB_CORE_STORAGE_SIZE, "Core storage is too small");
_Static_assert(_Alignof(struct tb_core) <= _Alignof(tb_core_storage_t), "Core storage is misaligned");

#endif /* TB_CORE_INTERNAL_H */
