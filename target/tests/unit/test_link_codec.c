#include "tb_core.h"
#include "tb_test.h"

#include <inttypes.h>
#include <stdlib.h>
#include <string.h>

static size_t unhex(const char *text, uint8_t *bytes, size_t capacity) {
    if (strcmp(text, "-") == 0) return 0;
    size_t n = strlen(text);
    TB_CHECK(n % 2u == 0u && n / 2u <= capacity);
    if (n % 2u != 0u || n / 2u > capacity) exit(2);
    for (size_t i = 0; i < n / 2u; ++i) {
        unsigned int value = 0;
        char pair[3] = {text[2u * i], text[2u * i + 1u], '\0'};
        if (sscanf(pair, "%2x", &value) != 1) exit(2);
        bytes[i] = (uint8_t)value;
    }
    return n / 2u;
}

static tb_link_frame_t expected_frame(uint8_t type, uint32_t seq, uint64_t t_ns,
                                      const uint64_t v[5], const uint8_t *data, size_t n) {
    tb_link_frame_t f = {0};
    f.version = TB_LINK_VERSION; f.type = type; f.seq = seq; f.t_ns = t_ns;
    switch (type) {
    case TB_LINK_HELLO:
        f.payload.hello = (tb_link_hello_t){(uint8_t)v[0], (uint8_t)v[1], (uint16_t)v[2], (uint32_t)v[3]};
        break;
    case TB_LINK_GPIO_OUT:
        f.payload.gpio_out = (tb_link_gpio_out_t){(uint8_t)v[0], (uint8_t)v[1], (uint8_t)v[2], (uint8_t)v[3]};
        break;
    case TB_LINK_GPIO_IN:
        f.payload.gpio_in = (tb_link_gpio_in_t){(uint8_t)v[0], (uint8_t)v[1]};
        break;
    case TB_LINK_PWM:
        f.payload.pwm = (tb_pwm_t){(uint8_t)v[0], (uint16_t)v[1], (uint16_t)v[2], (uint32_t)v[3], (uint8_t)v[4]};
        break;
    case TB_LINK_I2C_XFER_REQ:
        f.payload.i2c_req.bus = (uint8_t)v[0];
        f.payload.i2c_req.address = (uint8_t)v[1];
        f.payload.i2c_req.stop = (uint8_t)v[2];
        f.payload.i2c_req.read_len = (uint16_t)v[3];
        f.payload.i2c_req.write_len = (uint16_t)n;
        memcpy(f.payload.i2c_req.data, data, n);
        break;
    case TB_LINK_I2C_XFER_RESP:
        f.payload.i2c_resp.status = (uint8_t)v[0];
        f.payload.i2c_resp.read_len = (uint16_t)n;
        memcpy(f.payload.i2c_resp.data, data, n);
        break;
    case TB_LINK_PHYS:
        f.payload.phys = (tb_link_phys_t){(uint8_t)v[0], (uint8_t)v[1], (uint32_t)v[2]};
        break;
    case TB_LINK_TIME_SYNC:
        f.payload.time_sync = (tb_link_time_sync_t){(uint8_t)v[0], v[1]};
        break;
    case TB_LINK_FAULT:
        f.payload.fault = (tb_link_fault_t){(uint8_t)v[0], (uint8_t)v[1], (uint8_t)v[2], (uint8_t)v[3]};
        break;
    case TB_LINK_NOTICE:
        f.payload.notice = (tb_link_notice_t){(uint8_t)v[0], (uint8_t)v[1], (uint8_t)v[2], (uint32_t)v[3]};
        break;
    default: TB_CHECK(0); break;
    }
    return f;
}

static int matches(const tb_link_frame_t *f, uint64_t type, uint64_t seq, uint64_t t_ns,
                   const uint64_t v[5], const uint8_t *data, size_t n) {
    if (f->version != TB_LINK_VERSION || f->type != type || f->seq != seq || f->t_ns != t_ns) return 0;
    uint64_t actual[5] = {0};
    const uint8_t *blob = data;
    size_t blob_len = 0;
    switch (f->type) {
    case TB_LINK_HELLO:
        actual[0] = f->payload.hello.role; actual[1] = f->payload.hello.gpio_count;
        actual[2] = f->payload.hello.pwm_range; actual[3] = f->payload.hello.capabilities;
        break;
    case TB_LINK_GPIO_OUT:
        actual[0] = f->payload.gpio_out.pin; actual[1] = f->payload.gpio_out.level;
        actual[2] = f->payload.gpio_out.select; actual[3] = f->payload.gpio_out.pull;
        break;
    case TB_LINK_GPIO_IN:
        actual[0] = f->payload.gpio_in.pin; actual[1] = f->payload.gpio_in.level;
        break;
    case TB_LINK_PWM:
        actual[0] = f->payload.pwm.pin; actual[1] = f->payload.pwm.range;
        actual[2] = f->payload.pwm.duty; actual[3] = f->payload.pwm.frequency_hz;
        actual[4] = f->payload.pwm.mode;
        break;
    case TB_LINK_I2C_XFER_REQ:
        actual[0] = f->payload.i2c_req.bus; actual[1] = f->payload.i2c_req.address;
        actual[2] = f->payload.i2c_req.stop; actual[3] = f->payload.i2c_req.read_len;
        blob_len = f->payload.i2c_req.write_len; blob = f->payload.i2c_req.data;
        break;
    case TB_LINK_I2C_XFER_RESP:
        actual[0] = f->payload.i2c_resp.status;
        blob_len = f->payload.i2c_resp.read_len; blob = f->payload.i2c_resp.data;
        break;
    case TB_LINK_PHYS:
        actual[0] = f->payload.phys.pin; actual[1] = f->payload.phys.kind;
        actual[2] = f->payload.phys.value;
        break;
    case TB_LINK_TIME_SYNC:
        actual[0] = f->payload.time_sync.mode; actual[1] = f->payload.time_sync.host_ns;
        break;
    case TB_LINK_FAULT:
        actual[0] = f->payload.fault.scope; actual[1] = f->payload.fault.resource;
        actual[2] = f->payload.fault.address; actual[3] = f->payload.fault.kind;
        break;
    case TB_LINK_NOTICE:
        actual[0] = f->payload.notice.kind; actual[1] = f->payload.notice.pin;
        actual[2] = f->payload.notice.level; actual[3] = f->payload.notice.related_seq;
        break;
    default: return 0;
    }
    return memcmp(v, actual, sizeof actual) == 0 && blob_len == n && memcmp(data, blob, n) == 0;
}

static void rejects_unchanged(const uint8_t *wire, size_t length, tb_link_error_t error) {
    tb_link_frame_t output;
    memset(&output, 0xa5, sizeof output);
    unsigned char before[sizeof output];
    memcpy(before, &output, sizeof output);
    TB_CHECK_EQ_U(tb_link_decode(wire, length, &output), error);
    TB_CHECK(memcmp(&output, before, sizeof output) == 0);
}

static void check_valid(const uint8_t *wire, size_t length, uint64_t type, uint64_t seq,
                        uint64_t t_ns, const uint64_t values[5], const uint8_t *data, size_t n) {
    tb_link_frame_t expected = expected_frame((uint8_t)type, (uint32_t)seq, t_ns, values, data, n);
    uint8_t output[TB_LINK_MAX_FRAME + 2u];
    memset(output, 0xa5, sizeof output);
    size_t written = SIZE_MAX;
    TB_CHECK_EQ_U(tb_link_encode(&expected, output + 1, length, &written), TB_LINK_OK);
    TB_CHECK_EQ_U(written, length);
    TB_CHECK(memcmp(output + 1, wire, length) == 0);
    TB_CHECK_EQ_U(output[0], 0xa5);
    for (size_t i = length + 1u; i < sizeof output; ++i) TB_CHECK_EQ_U(output[i], 0xa5);
    tb_link_frame_t decoded = {0};
    TB_CHECK_EQ_U(tb_link_decode(wire, length, &decoded), TB_LINK_OK);
    TB_CHECK(matches(&decoded, type, seq, t_ns, values, data, n));
    memset(output, 0xa5, sizeof output);
    for (size_t cap = 0; cap < length; ++cap) {
        written = SIZE_MAX;
        TB_CHECK_EQ_U(tb_link_encode(&expected, output, cap, &written), TB_LINK_CAPACITY);
        TB_CHECK_EQ_U(written, SIZE_MAX);
        for (size_t i = 0; i < sizeof output; ++i) TB_CHECK_EQ_U(output[i], 0xa5);
    }
    for (size_t prefix = 0; prefix < length; ++prefix) {
        uint8_t *short_wire = malloc(prefix == 0u ? 1u : prefix);
        if (short_wire == NULL) exit(2);
        memcpy(short_wire, wire, prefix);
        rejects_unchanged(short_wire, prefix, TB_LINK_SHORT);
        free(short_wire);
    }
    memcpy(output, wire, length);
    output[length] = 0;
    rejects_unchanged(output, length + 1u, TB_LINK_LENGTH);
    for (size_t i = 0; i < length; ++i) {
        memcpy(output, wire, length);
        output[i] ^= 1u;
        if (tb_link_decode(output, length, &decoded) == TB_LINK_OK)
            TB_CHECK(!matches(&decoded, type, seq, t_ns, values, data, n));
    }
}

static void golden_vectors(void) {
    FILE *file = fopen(TB_LINK_VECTORS, "r");
    TB_CHECK(file != NULL);
    if (file == NULL) return;
    char line[8192];
    unsigned int count = 0, valid = 0, types = 0;
    while (fgets(line, (int)sizeof line, file) != NULL) {
        if (line[0] == '#' || line[0] == '\n') continue;
        char name[64], data_hex[TB_I2C_MAX_DATA * 2u + 1u], wire_hex[TB_LINK_MAX_FRAME * 2u + 1u];
        unsigned int error = 0;
        uint64_t type = 0, seq = 0, t_ns = 0, values[5] = {0};
        int columns = sscanf(line, "%63s %u %" SCNu64 " %" SCNu64 " %" SCNu64
            " %" SCNu64 " %" SCNu64 " %" SCNu64 " %" SCNu64 " %" SCNu64 " %1024s %2084s",
            name, &error, &type, &seq, &t_ns, &values[0], &values[1], &values[2], &values[3], &values[4],
            data_hex, wire_hex);
        TB_CHECK_EQ_U(columns, 12);
        if (columns != 12) break;
        fprintf(stderr, "vector: %s\n", name);
        uint8_t data[TB_I2C_MAX_DATA], bytes[TB_LINK_MAX_FRAME];
        size_t n = unhex(data_hex, data, sizeof data);
        size_t length = unhex(wire_hex, bytes, sizeof bytes);
        uint8_t *wire = malloc(length == 0u ? 1u : length);
        if (wire == NULL) exit(2);
        memcpy(wire, bytes, length);
        if (error == TB_LINK_OK) {
            check_valid(wire, length, type, seq, t_ns, values, data, n);
            TB_CHECK(type >= 1u && type <= 10u);
            if (type >= 1u && type <= 10u) types |= 1u << (unsigned int)type;
            ++valid;
        } else rejects_unchanged(wire, length, (tb_link_error_t)error);
        free(wire);
        ++count;
    }
    TB_CHECK(!ferror(file));
    TB_CHECK_EQ_U(fclose(file), 0);
    TB_CHECK_EQ_U(types, 0x7fe);
    TB_CHECK_EQ_U(valid, 30);
    TB_CHECK_EQ_U(count, 85);
}

static void invalid_encode(void) {
    tb_link_frame_t frames[] = {
        {.type = 0}, {.type = 11},
        {.type = TB_LINK_HELLO, .payload.hello = {0, 28, 1024, 31}},
        {.type = TB_LINK_HELLO, .payload.hello = {1, 27, 1024, 31}},
        {.type = TB_LINK_HELLO, .payload.hello = {1, 28, 1, 31}},
        {.type = TB_LINK_HELLO, .payload.hello = {1, 28, 1024, 32}},
        {.type = TB_LINK_GPIO_OUT, .payload.gpio_out = {28, 0, 0, 0}},
        {.type = TB_LINK_GPIO_OUT, .payload.gpio_out = {0, 2, 0, 0}},
        {.type = TB_LINK_GPIO_OUT, .payload.gpio_out = {0, 0, 8, 0}},
        {.type = TB_LINK_GPIO_OUT, .payload.gpio_out = {0, 0, 0, 3}},
        {.type = TB_LINK_GPIO_IN, .payload.gpio_in = {28, 0}},
        {.type = TB_LINK_GPIO_IN, .payload.gpio_in = {0, 3}},
        {.type = TB_LINK_PWM, .payload.pwm = {28, 1024, 0, 1, 1}},
        {.type = TB_LINK_PWM, .payload.pwm = {0, 1023, 0, 1, 1}},
        {.type = TB_LINK_PWM, .payload.pwm = {0, 1024, 1025, 1, 1}},
        {.type = TB_LINK_PWM, .payload.pwm = {0, 1024, 0, 0, 1}},
        {.type = TB_LINK_PWM, .payload.pwm = {0, 1024, 0, 1, 0}},
        {.type = TB_LINK_PWM, .payload.pwm = {0, 1024, 0, 1, 3}},
        {.type = TB_LINK_I2C_XFER_REQ, .payload.i2c_req = {.address = 128, .read_len = 1}},
        {.type = TB_LINK_I2C_XFER_REQ, .payload.i2c_req = {.stop = 2, .read_len = 1}},
        {.type = TB_LINK_I2C_XFER_REQ, .payload.i2c_req = {.read_len = 513}},
        {.type = TB_LINK_I2C_XFER_REQ, .payload.i2c_req = {.write_len = 513}},
        {.type = TB_LINK_I2C_XFER_REQ},
        {.type = TB_LINK_I2C_XFER_RESP, .payload.i2c_resp = {.status = 3}},
        {.type = TB_LINK_I2C_XFER_RESP, .payload.i2c_resp = {.read_len = 513}},
        {.type = TB_LINK_I2C_XFER_RESP, .payload.i2c_resp = {.status = 1, .read_len = 1}},
        {.type = TB_LINK_PHYS, .payload.phys = {28, 1, 0}},
        {.type = TB_LINK_PHYS, .payload.phys = {0, 0, 0}},
        {.type = TB_LINK_TIME_SYNC, .payload.time_sync = {2, 0}},
        {.type = TB_LINK_FAULT, .payload.fault = {0, 0, 0, 0}},
        {.type = TB_LINK_FAULT, .payload.fault = {1, 28, 0, 0}},
        {.type = TB_LINK_FAULT, .payload.fault = {1, 0, 1, 0}},
        {.type = TB_LINK_FAULT, .payload.fault = {1, 0, 0, 4}},
        {.type = TB_LINK_FAULT, .payload.fault = {2, 0, 128, 0}},
        {.type = TB_LINK_FAULT, .payload.fault = {2, 0, 0, 1}},
        {.type = TB_LINK_NOTICE, .payload.notice = {0, 0, 0, 0}},
        {.type = TB_LINK_NOTICE, .payload.notice = {3, 0, 0, 0}},
        {.type = TB_LINK_NOTICE, .payload.notice = {1, 28, 0, 0}},
        {.type = TB_LINK_NOTICE, .payload.notice = {1, 0, 2, 0}},
        {.type = TB_LINK_NOTICE, .payload.notice = {2, 0, 0, 0}},
        {.type = TB_LINK_NOTICE, .payload.notice = {2, 255, 1, 0}}
    };
    uint8_t buffer[TB_LINK_MAX_FRAME];
    memset(buffer, 0xa5, sizeof buffer);
    for (size_t i = 0; i < sizeof frames / sizeof frames[0]; ++i) {
        frames[i].version = TB_LINK_VERSION;
        size_t written = SIZE_MAX;
        TB_CHECK_EQ_U(tb_link_encode(&frames[i], buffer, sizeof buffer, &written),
                      i < 2u ? TB_LINK_TYPE_ERROR : TB_LINK_PAYLOAD);
        TB_CHECK_EQ_U(written, SIZE_MAX);
        for (size_t j = 0; j < sizeof buffer; ++j) TB_CHECK_EQ_U(buffer[j], 0xa5);
    }
    tb_link_frame_t f = {.version = TB_LINK_VERSION, .type = TB_LINK_GPIO_IN};
    size_t written = 0;
    TB_CHECK_EQ_U(tb_link_encode(NULL, buffer, sizeof buffer, &written), TB_LINK_ARGUMENT);
    TB_CHECK_EQ_U(tb_link_encode(&f, NULL, sizeof buffer, &written), TB_LINK_ARGUMENT);
    TB_CHECK_EQ_U(tb_link_encode(&f, buffer, sizeof buffer, NULL), TB_LINK_ARGUMENT);
    TB_CHECK_EQ_U(tb_link_decode(NULL, 0, &f), TB_LINK_ARGUMENT);
    TB_CHECK_EQ_U(tb_link_decode(buffer, 0, NULL), TB_LINK_ARGUMENT);
    for (unsigned int version = 0; version <= UINT8_MAX; ++version) {
        if (version == TB_LINK_VERSION) continue;
        f.version = (uint8_t)version;
        written = SIZE_MAX;
        TB_CHECK_EQ_U(tb_link_encode(&f, buffer, sizeof buffer, &written), TB_LINK_VERSION_ERROR);
        TB_CHECK_EQ_U(written, SIZE_MAX);
        for (size_t i = 0; i < sizeof buffer; ++i) TB_CHECK_EQ_U(buffer[i], 0xa5);
    }
}

int main(void) {
    golden_vectors();
    invalid_encode();
    return tb_test_result();
}
