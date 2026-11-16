#include "tb_core.h"

#include <string.h>

static uint16_t get16(const uint8_t *p) {
    return (uint16_t)((uint16_t)p[0] | (uint16_t)((uint16_t)p[1] << 8));
}
static uint32_t get32(const uint8_t *p) {
    return (uint32_t)get16(p) | ((uint32_t)get16(p + 2) << 16);
}
static uint64_t get64(const uint8_t *p) {
    return (uint64_t)get32(p) | ((uint64_t)get32(p + 4) << 32);
}
static void put16(uint8_t *p, uint16_t v) {
    p[0] = (uint8_t)v;
    p[1] = (uint8_t)(v >> 8);
}
static void put32(uint8_t *p, uint32_t v) {
    put16(p, (uint16_t)v);
    put16(p + 2, (uint16_t)(v >> 16));
}
static void put64(uint8_t *p, uint64_t v) {
    put32(p, (uint32_t)v);
    put32(p + 4, (uint32_t)(v >> 32));
}

static tb_link_error_t payload_size(const tb_link_frame_t *f, size_t *size) {
    switch (f->type) {
    case TB_LINK_HELLO: {
        const tb_link_hello_t *p = &f->payload.hello;
        if ((p->role != TB_ROLE_TARGET && p->role != TB_ROLE_HOST) ||
            p->gpio_count != TB_GPIO_COUNT || p->pwm_range != TB_PWM_RANGE ||
            (p->capabilities & ~(uint32_t)TB_CAP_ALL) != 0u) return TB_LINK_PAYLOAD;
        *size = 8;
        break;
    }
    case TB_LINK_GPIO_OUT: {
        const tb_link_gpio_out_t *p = &f->payload.gpio_out;
        if (p->pin >= TB_GPIO_COUNT || p->level > 1u || p->select > TB_SELECT_ALT5 ||
            p->pull > TB_PULL_UP) return TB_LINK_PAYLOAD;
        *size = 4;
        break;
    }
    case TB_LINK_GPIO_IN:
        if (f->payload.gpio_in.pin >= TB_GPIO_COUNT || f->payload.gpio_in.level > TB_INPUT_RELEASE)
            return TB_LINK_PAYLOAD;
        *size = 2;
        break;
    case TB_LINK_PWM: {
        const tb_pwm_t *p = &f->payload.pwm;
        if (p->pin >= TB_GPIO_COUNT || p->range != TB_PWM_RANGE || p->duty > p->range ||
            p->frequency_hz == 0u || (p->mode != TB_PWM_MODE_MS && p->mode != TB_PWM_MODE_BALANCED))
            return TB_LINK_PAYLOAD;
        *size = 10;
        break;
    }
    case TB_LINK_I2C_XFER_REQ: {
        const tb_i2c_request_t *p = &f->payload.i2c_req;
        if (p->address > 127u || p->stop > 1u || p->write_len > TB_I2C_MAX_DATA ||
            p->read_len > TB_I2C_MAX_DATA || (p->write_len == 0u && p->read_len == 0u))
            return TB_LINK_PAYLOAD;
        *size = 7u + p->write_len;
        break;
    }
    case TB_LINK_I2C_XFER_RESP: {
        const tb_i2c_response_t *p = &f->payload.i2c_resp;
        if (p->status > TB_I2C_TIMEOUT || p->read_len > TB_I2C_MAX_DATA ||
            (p->status != TB_I2C_OK && p->read_len != 0u)) return TB_LINK_PAYLOAD;
        *size = 3u + p->read_len;
        break;
    }
    case TB_LINK_PHYS:
        if (f->payload.phys.pin >= TB_GPIO_COUNT || f->payload.phys.kind != TB_PHYS_DISTANCE_MM)
            return TB_LINK_PAYLOAD;
        *size = 6;
        break;
    case TB_LINK_TIME_SYNC:
        if (f->payload.time_sync.mode > TB_SYNC_RESPONSE) return TB_LINK_PAYLOAD;
        *size = 9;
        break;
    case TB_LINK_FAULT: {
        const tb_link_fault_t *p = &f->payload.fault;
        if (p->scope == TB_FAULT_GPIO) {
            if (p->resource >= TB_GPIO_COUNT || p->address != 0u || p->kind > TB_FAULT_DISCONNECT)
                return TB_LINK_PAYLOAD;
        } else if (p->scope == TB_FAULT_I2C) {
            if (p->address > 127u || (p->kind != TB_FAULT_CLEAR &&
                p->kind != TB_FAULT_DISCONNECT && p->kind != TB_FAULT_NAK)) return TB_LINK_PAYLOAD;
        } else return TB_LINK_PAYLOAD;
        *size = 4;
        break;
    }
    case TB_LINK_NOTICE: {
        const tb_link_notice_t *p = &f->payload.notice;
        if (p->kind == TB_NOTICE_INPUT_APPLIED) {
            if (p->pin >= TB_GPIO_COUNT || p->level > 1u) return TB_LINK_PAYLOAD;
        } else if (p->kind == TB_NOTICE_I2C_TIMEOUT) {
            if (p->pin != TB_NOTICE_NO_PIN || p->level != 0u) return TB_LINK_PAYLOAD;
        } else return TB_LINK_PAYLOAD;
        *size = 7;
        break;
    }
    default: return TB_LINK_TYPE_ERROR;
    }
    return TB_LINK_OK;
}

tb_link_error_t tb_link_encode(const tb_link_frame_t *frame, uint8_t *buffer,
                               size_t capacity, size_t *written) {
    if (frame == NULL || buffer == NULL || written == NULL) return TB_LINK_ARGUMENT;
    if (frame->version != TB_LINK_VERSION) return TB_LINK_VERSION_ERROR;
    size_t len = 0;
    tb_link_error_t error = payload_size(frame, &len);
    if (error != TB_LINK_OK) return error;
    if (capacity < TB_LINK_HEADER_SIZE + len) return TB_LINK_CAPACITY;
    put16(buffer, TB_LINK_MAGIC);
    buffer[2] = frame->version;
    buffer[3] = frame->type;
    put32(buffer + 4, frame->seq);
    put64(buffer + 8, frame->t_ns);
    put16(buffer + 16, (uint16_t)len);
    uint8_t *p = buffer + TB_LINK_HEADER_SIZE;
    switch (frame->type) {
    case TB_LINK_HELLO:
        p[0] = frame->payload.hello.role;
        p[1] = frame->payload.hello.gpio_count;
        put16(p + 2, frame->payload.hello.pwm_range);
        put32(p + 4, frame->payload.hello.capabilities);
        break;
    case TB_LINK_GPIO_OUT:
        p[0] = frame->payload.gpio_out.pin;
        p[1] = frame->payload.gpio_out.level;
        p[2] = frame->payload.gpio_out.select;
        p[3] = frame->payload.gpio_out.pull;
        break;
    case TB_LINK_GPIO_IN:
        p[0] = frame->payload.gpio_in.pin;
        p[1] = frame->payload.gpio_in.level;
        break;
    case TB_LINK_PWM:
        p[0] = frame->payload.pwm.pin;
        put16(p + 1, frame->payload.pwm.range);
        put16(p + 3, frame->payload.pwm.duty);
        put32(p + 5, frame->payload.pwm.frequency_hz);
        p[9] = frame->payload.pwm.mode;
        break;
    case TB_LINK_I2C_XFER_REQ:
        p[0] = frame->payload.i2c_req.bus;
        p[1] = frame->payload.i2c_req.address;
        p[2] = frame->payload.i2c_req.stop;
        put16(p + 3, frame->payload.i2c_req.write_len);
        put16(p + 5, frame->payload.i2c_req.read_len);
        memcpy(p + 7, frame->payload.i2c_req.data, frame->payload.i2c_req.write_len);
        break;
    case TB_LINK_I2C_XFER_RESP:
        p[0] = frame->payload.i2c_resp.status;
        put16(p + 1, frame->payload.i2c_resp.read_len);
        memcpy(p + 3, frame->payload.i2c_resp.data, frame->payload.i2c_resp.read_len);
        break;
    case TB_LINK_PHYS:
        p[0] = frame->payload.phys.pin;
        p[1] = frame->payload.phys.kind;
        put32(p + 2, frame->payload.phys.value);
        break;
    case TB_LINK_TIME_SYNC:
        p[0] = frame->payload.time_sync.mode;
        put64(p + 1, frame->payload.time_sync.host_ns);
        break;
    case TB_LINK_FAULT:
        p[0] = frame->payload.fault.scope;
        p[1] = frame->payload.fault.resource;
        p[2] = frame->payload.fault.address;
        p[3] = frame->payload.fault.kind;
        break;
    case TB_LINK_NOTICE:
        p[0] = frame->payload.notice.kind;
        p[1] = frame->payload.notice.pin;
        p[2] = frame->payload.notice.level;
        put32(p + 3, frame->payload.notice.related_seq);
        break;
    default: break; /* Validated before writing. */
    }
    *written = TB_LINK_HEADER_SIZE + len;
    return TB_LINK_OK;
}

tb_link_error_t tb_link_decode(const uint8_t *buffer, size_t length, tb_link_frame_t *frame) {
    if (buffer == NULL || frame == NULL) return TB_LINK_ARGUMENT;
    if (length < TB_LINK_HEADER_SIZE) return TB_LINK_SHORT;
    if (get16(buffer) != TB_LINK_MAGIC) return TB_LINK_MAGIC_ERROR;
    if (buffer[2] != TB_LINK_VERSION) return TB_LINK_VERSION_ERROR;
    if (buffer[3] < TB_LINK_HELLO || buffer[3] > TB_LINK_NOTICE) return TB_LINK_TYPE_ERROR;
    size_t len = get16(buffer + 16);
    if (len > TB_LINK_MAX_PAYLOAD) return TB_LINK_LENGTH;
    if (length < TB_LINK_HEADER_SIZE + len) return TB_LINK_SHORT;
    if (length != TB_LINK_HEADER_SIZE + len) return TB_LINK_LENGTH;
    const uint8_t *p = buffer + TB_LINK_HEADER_SIZE;
    tb_link_frame_t result = {0};
    result.version = buffer[2];
    result.type = buffer[3];
    result.seq = get32(buffer + 4);
    result.t_ns = get64(buffer + 8);
    switch (result.type) {
    case TB_LINK_HELLO:
        if (len != 8u) return TB_LINK_LENGTH;
        result.payload.hello = (tb_link_hello_t){p[0], p[1], get16(p + 2), get32(p + 4)};
        break;
    case TB_LINK_GPIO_OUT:
        if (len != 4u) return TB_LINK_LENGTH;
        result.payload.gpio_out = (tb_link_gpio_out_t){p[0], p[1], p[2], p[3]};
        break;
    case TB_LINK_GPIO_IN:
        if (len != 2u) return TB_LINK_LENGTH;
        result.payload.gpio_in = (tb_link_gpio_in_t){p[0], p[1]};
        break;
    case TB_LINK_PWM:
        if (len != 10u) return TB_LINK_LENGTH;
        result.payload.pwm = (tb_pwm_t){p[0], get16(p + 1), get16(p + 3), get32(p + 5), p[9]};
        break;
    case TB_LINK_I2C_XFER_REQ: {
        if (len < 7u) return TB_LINK_LENGTH;
        tb_i2c_request_t *q = &result.payload.i2c_req;
        q->bus = p[0]; q->address = p[1]; q->stop = p[2];
        q->write_len = get16(p + 3); q->read_len = get16(p + 5);
        if (q->write_len > TB_I2C_MAX_DATA || q->read_len > TB_I2C_MAX_DATA)
            return TB_LINK_PAYLOAD;
        if (len != 7u + q->write_len) return TB_LINK_LENGTH;
        memcpy(q->data, p + 7, q->write_len);
        break;
    }
    case TB_LINK_I2C_XFER_RESP: {
        if (len < 3u) return TB_LINK_LENGTH;
        tb_i2c_response_t *q = &result.payload.i2c_resp;
        q->status = p[0]; q->read_len = get16(p + 1);
        if (q->read_len > TB_I2C_MAX_DATA) return TB_LINK_PAYLOAD;
        if (len != 3u + q->read_len) return TB_LINK_LENGTH;
        memcpy(q->data, p + 3, q->read_len);
        break;
    }
    case TB_LINK_PHYS:
        if (len != 6u) return TB_LINK_LENGTH;
        result.payload.phys = (tb_link_phys_t){p[0], p[1], get32(p + 2)};
        break;
    case TB_LINK_TIME_SYNC:
        if (len != 9u) return TB_LINK_LENGTH;
        result.payload.time_sync = (tb_link_time_sync_t){p[0], get64(p + 1)};
        break;
    case TB_LINK_FAULT:
        if (len != 4u) return TB_LINK_LENGTH;
        result.payload.fault = (tb_link_fault_t){p[0], p[1], p[2], p[3]};
        break;
    case TB_LINK_NOTICE:
        if (len != 7u) return TB_LINK_LENGTH;
        result.payload.notice = (tb_link_notice_t){p[0], p[1], p[2], get32(p + 3)};
        break;
    default: return TB_LINK_TYPE_ERROR;
    }
    size_t expected = 0;
    tb_link_error_t error = payload_size(&result, &expected);
    if (error != TB_LINK_OK) return error;
    *frame = result;
    return TB_LINK_OK;
}
