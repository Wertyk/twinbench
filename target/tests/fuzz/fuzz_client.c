/* Robustness harness: generated client-side API calls go into the core — GPIO
 * commands, event registration, I2C transfers and HC-SR04 echo scheduling —
 * interleaved with bench input, host replies and PHYS frames, session resets
 * and time. Input layout: one setup byte, then records of an operation byte, a
 * selector byte and arguments. */
#include "fuzz_common.h"

/* Only the first bytes of an I2C payload come from the input; the rest stay zero. */
#define FUZZ_I2C_BYTES 8u
/* Argument bytes of one generated GPIO command: covers every argument except the event form. */
#define FUZZ_COMMAND_BYTES 12u
_Static_assert(sizeof(((tb_gpio_command_t *)0)->argument) >= FUZZ_COMMAND_BYTES, "command argument is smaller than its record");

static tb_fuzz_bench_t bench;
static uint32_t pending[TB_I2C_MAX_PENDING];
static size_t pending_count;
static uint32_t host_seq;

static uint16_t fuzz_u16(tb_fuzz_input_t *input) {
    const uint16_t low = fuzz_u8(input);
    const uint16_t high = fuzz_u8(input);
    return (uint16_t)(low | (uint16_t)(high << 8));
}

static void fuzz_fill(tb_fuzz_input_t *input, uint8_t *bytes, size_t size) {
    for (size_t i = 0; i < size && i < FUZZ_I2C_BYTES; ++i) {
        bytes[i] = fuzz_u8(input);
    }
}

/* Mostly a seq this run opened (possibly already closed), sometimes an arbitrary one. */
static uint32_t fuzz_seq(tb_fuzz_input_t *input, uint8_t selector) {
    if (pending_count != 0u && (selector & 0x80u) == 0u) {
        return pending[selector % pending_count];
    }
    uint32_t seq = 0;
    for (unsigned shift = 0; shift < 32u; shift += 8u) {
        seq |= (uint32_t)fuzz_u8(input) << shift;
    }
    return seq;
}

int LLVMFuzzerTestOneInput(const uint8_t *data, size_t size) {
    tb_fuzz_input_t input = {data, size};
    const uint8_t setup = fuzz_u8(&input);
    fuzz_bench_init(&bench, setup);
    pending_count = 0;
    host_seq = 1u;
    /* Bit 5 binds an HC-SR04 the way the official sample wires it: trigger 13, echo 25. */
    if ((setup & 32u) != 0u && tb_hcsr04_configure(bench.core, 13u, 25u) != TB_OK) {
        abort();
    }
    /* Bit 2 runs the calls without a host session. */
    if ((setup & 4u) == 0u) {
        fuzz_connect(&bench, TB_CAP_ALL);
    }
    while (input.size != 0u) {
        const uint8_t operation = fuzz_u8(&input);
        const uint8_t selector = fuzz_u8(&input);
        tb_status_t status = TB_OK;
        switch (operation % 20u) {
        case 4:
            status = tb_gpio_input(bench.core, selector, fuzz_u8(&input), bench.now + fuzz_u8(&input));
            break;
        case 5: {
            const tb_event_registration_t event = {fuzz_u8(&input), fuzz_u8(&input), fuzz_u8(&input)};
            status = tb_event_add(bench.core, selector, &event);
            break;
        }
        case 6:
            status = tb_event_remove(bench.core, selector, fuzz_u8(&input));
            break;
        case 7:
            tb_event_remove_owner(bench.core, selector);
            break;
        case 8: {
            tb_i2c_request_t request;
            uint32_t seq = 0;
            memset(&request, 0, sizeof(request));
            request.bus = selector;
            request.address = fuzz_u8(&input);
            request.stop = fuzz_u8(&input);
            request.write_len = fuzz_u16(&input);
            request.read_len = fuzz_u16(&input);
            fuzz_fill(&input, request.data, request.write_len < TB_I2C_MAX_DATA ? request.write_len : TB_I2C_MAX_DATA);
            status = tb_i2c_begin(bench.core, &request, bench.now + (uint64_t)fuzz_u8(&input) * 1000u, &seq);
            if (status == TB_OK && pending_count < TB_I2C_MAX_PENDING) {
                pending[pending_count++] = seq;
            }
            break;
        }
        case 9: {
            tb_i2c_response_t response;
            memset(&response, 0, sizeof(response));
            response.status = fuzz_u8(&input);
            response.read_len = fuzz_u16(&input);
            fuzz_fill(&input, response.data, response.read_len < TB_I2C_MAX_DATA ? response.read_len : TB_I2C_MAX_DATA);
            status = tb_i2c_complete(bench.core, fuzz_seq(&input, selector), &response);
            break;
        }
        case 10: {
            tb_i2c_response_t response;
            status = tb_i2c_take(bench.core, fuzz_seq(&input, selector), &response);
            break;
        }
        case 11:
            status = tb_i2c_cancel(bench.core, fuzz_seq(&input, selector));
            break;
        case 12:
            tb_i2c_expire(bench.core);
            break;
        case 13: {
            uint64_t deadline = 0;
            status = tb_i2c_next_deadline(bench.core, &deadline);
            break;
        }
        case 14:
            tb_link_session_reset(bench.core);
            if ((selector & 1u) != 0u) {
                fuzz_connect(&bench, TB_CAP_ALL);
            }
            break;
        case 15:
            bench.now += (uint64_t)fuzz_u8(&input) << (selector % 32u);
            (void)tb_link_dropped(bench.core);
            break;
        case 16: {
            /* A host PHYS frame: any pin, kind and distance, due now or shortly. */
            tb_link_frame_t frame = {.version = TB_LINK_VERSION, .type = TB_LINK_PHYS, .seq = ++host_seq};
            frame.payload.phys.pin = selector;
            frame.payload.phys.kind = fuzz_u8(&input);
            for (unsigned shift = 0; shift < 32u; shift += 8u) {
                frame.payload.phys.value |= (uint32_t)fuzz_u8(&input) << shift;
            }
            frame.t_ns = bench.now + (uint64_t)fuzz_u8(&input) * 1000u;
            status = tb_link_receive(bench.core, &frame);
            break;
        }
        case 17: {
            uint64_t deadline = 0, fall = 0;
            tb_hcsr04_expire(bench.core);
            status = tb_hcsr04_next_deadline(bench.core, &deadline);
            /* A pending fall is pending work: it cannot precede the earliest deadline. */
            if (tb_hcsr04_next_fall(bench.core, &fall) == TB_OK && (status != TB_OK || fall < deadline)) {
                abort();
            }
            break;
        }
        default: {
            /* Kind, pin and every argument byte are arbitrary, including invalid ones. */
            tb_gpio_command_t command;
            memset(&command, 0, sizeof(command));
            command.kind = fuzz_u8(&input);
            command.pin = selector;
            if (command.kind == TB_GPIO_ADD_EVENT) {
                command.argument.event = (tb_event_registration_t){fuzz_u8(&input), fuzz_u8(&input), fuzz_u8(&input)};
            } else {
                uint8_t raw[FUZZ_COMMAND_BYTES];
                for (size_t i = 0; i < sizeof(raw); ++i) {
                    raw[i] = fuzz_u8(&input);
                }
                memcpy(&command.argument, raw, sizeof(raw));
            }
            tb_gpio_result_t result = {0};
            status = tb_gpio_execute(bench.core, &command, &result);
            break;
        }
        }
        if (status > TB_ENOTSUP) {
            abort();
        }
    }
    return 0;
}
