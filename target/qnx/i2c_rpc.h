#ifndef TB_I2C_RPC_H
#define TB_I2C_RPC_H

#include <stddef.h>
#include <stdint.h>
#include <sys/iomsg.h>

#define TB_I2C_SERVICE "twinbench-i2c"
#define TB_I2C_RPC_TYPE (_IO_MAX + 1)
#define TB_I2C_RPC_VERSION 1u
#define TB_I2C_RPC_DATA 512u
/* Target-monotonic RPC budget, allowing for QEMU TCG scheduling. */
#define TB_I2C_TIMEOUT_NS UINT64_C(2000000000)
#define TB_I2C_SEND_TIMEOUT_NS UINT64_C(3000000000)

/* Local native IPC only. Success status is read_len, followed by exactly that
 * many bytes; failures use MsgError. This is independent of the LINK wire ABI. */
typedef struct {
    uint16_t type, version;
    uint16_t write_len, read_len;
    uint8_t bus, address, stop, reserved;
    uint8_t data[TB_I2C_RPC_DATA];
} tb_i2c_rpc_t;

#define TB_I2C_RPC_HEADER offsetof(tb_i2c_rpc_t, data)

#endif
