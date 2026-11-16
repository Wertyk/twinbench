#include "../i2c_rpc.h"

#include <errno.h>
#include <hw/i2c.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/dispatch.h>
#include <sys/neutrino.h>
#include <sys/stat.h>
#include <time.h>

typedef struct {
    uint8_t address;
    unsigned speed;
} tb_i2c_device_t;

static bool arm_timeout(void) {
    uint64_t ns = TB_I2C_SEND_TIMEOUT_NS;
    return TimerTimeout(CLOCK_MONOTONIC, _NTO_TIMEOUT_SEND | _NTO_TIMEOUT_REPLY, NULL, &ns, NULL) == 0;
}

static i2c_status_t transfer(tb_i2c_device_t *device, const void *write_data, unsigned write_len,
                             void *read_data, unsigned read_len, unsigned stop) {
    if (write_len > TB_I2C_RPC_DATA || read_len > TB_I2C_RPC_DATA || stop > 1u ||
        (write_len == 0 && read_len == 0)) {
        return I2C_STATUS_DONE | I2C_STATUS_ERROR;
    }
    tb_i2c_rpc_t msg = {.type = TB_I2C_RPC_TYPE, .version = TB_I2C_RPC_VERSION,
        .bus = 1, .address = device->address, .stop = (uint8_t)stop,
        .write_len = (uint16_t)write_len, .read_len = (uint16_t)read_len};
    if (write_len != 0) {
        memcpy(msg.data, write_data, write_len);
    }
    int coid = name_open(TB_I2C_SERVICE, 0);
    if (coid == -1) {
        fprintf(stderr, "TB_I2C_NAME_OPEN_FAILED errno=%d INCONCLUSIVE\n", errno);
        return I2C_STATUS_DONE | I2C_STATUS_NACK;
    }
    uint8_t result[TB_I2C_RPC_DATA];
    long status = -1;
    if (arm_timeout()) {
        status = MsgSend(coid, &msg, TB_I2C_RPC_HEADER + write_len, result, read_len);
    }
    int error = errno;
    if (name_close(coid) == -1) {
        fprintf(stderr, "TB_I2C_NAME_CLOSE_FAILED errno=%d INCONCLUSIVE\n", errno);
    }
    if (status != (long)read_len) {
        fprintf(stderr, "TB_I2C_RPC_FAILED status=%ld errno=%d\n", status, error);
        return I2C_STATUS_DONE | I2C_STATUS_NACK;
    }
    if (read_len != 0) {
        memcpy(read_data, result, read_len);
    }
    return I2C_STATUS_DONE;
}

static void *device_init(int argc, char **argv) {
    (void)argc;
    (void)argv;
    struct stat existing;
    if (lstat("/dev/i2c1", &existing) == 0 || errno != ENOENT) {
        fprintf(stderr, "TB_I2C_BUSY /dev/i2c1 is unavailable\n");
        return NULL;
    }
    tb_i2c_device_t *device = calloc(1, sizeof(*device));
    if (device != NULL) {
        device->speed = 100000;
    }
    return device;
}

static void device_fini(void *context) {
    free(context);
}

static int set_address(void *context, unsigned address, i2c_addrfmt_t format) {
    tb_i2c_device_t *device = context;
    if (format != I2C_ADDRFMT_7BIT || address > 0x7fu) {
        errno = EINVAL;
        return -1;
    }
    device->address = (uint8_t)address;
    return 0;
}

static i2c_status_t send_data(void *context, void *buffer, unsigned length, unsigned stop) {
    return transfer(context, buffer, length, NULL, 0, stop);
}

static i2c_status_t receive_data(void *context, void *buffer, unsigned length, unsigned stop) {
    return transfer(context, NULL, 0, buffer, length, stop);
}

static i2c_status_t exchange(void *const context, void *const send_buffer, const uint32_t send_length,
                             void *const recv_buffer, const uint32_t recv_length) {
    return transfer(context, send_buffer, send_length, recv_buffer, recv_length, 1);
}

static int set_speed(void *context, unsigned speed, unsigned *actual) {
    tb_i2c_device_t *device = context;
    if (speed == 0 || speed > 400000u) {
        errno = EINVAL;
        return -1;
    }
    device->speed = speed;
    if (actual != NULL) {
        *actual = speed;
    }
    return 0;
}

static int version(i2c_libversion_t *info) {
    *info = (i2c_libversion_t){I2CLIB_VERSION_MAJOR, I2CLIB_VERSION_MINOR, I2CLIB_REVISION};
    return 0;
}

static int driver_info(void *context, i2c_driver_info_t *info) {
    (void)context;
    *info = (i2c_driver_info_t){.speed_mode = I2C_SPEED_STANDARD | I2C_SPEED_FAST,
        .addr_mode = I2C_ADDRFMT_7BIT, .caps = I2C_CAPS_FORCE_STOP};
    return 0;
}

static int reset_bus(void *context) {
    (void)context;
    return EOK;
}

int i2c_master_getfuncs(i2c_master_funcs_t *funcs, int size) {
    I2C_ADD_FUNC(i2c_master_funcs_t, funcs, init, device_init, size);
    I2C_ADD_FUNC(i2c_master_funcs_t, funcs, fini, device_fini, size);
    I2C_ADD_FUNC(i2c_master_funcs_t, funcs, send, send_data, size);
    I2C_ADD_FUNC(i2c_master_funcs_t, funcs, recv, receive_data, size);
    I2C_ADD_FUNC(i2c_master_funcs_t, funcs, xfer, exchange, size);
    I2C_ADD_FUNC(i2c_master_funcs_t, funcs, set_slave_addr, set_address, size);
    I2C_ADD_FUNC(i2c_master_funcs_t, funcs, set_bus_speed, set_speed, size);
    I2C_ADD_FUNC(i2c_master_funcs_t, funcs, version_info, version, size);
    I2C_ADD_FUNC(i2c_master_funcs_t, funcs, driver_info, driver_info, size);
    I2C_ADD_FUNC(i2c_master_funcs_t, funcs, bus_reset, reset_bus, size);
    return 0;
}
