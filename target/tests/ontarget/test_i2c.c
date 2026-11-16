#include "../../qnx/i2c_rpc.h"

#include <errno.h>
#include <fcntl.h>
#include <hw/i2c.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/dispatch.h>
#include <sys/neutrino.h>
#include <sys/procfs.h>
#include <sys/states.h>
#include <time.h>
#include <unistd.h>

static unsigned checks, failures;

static void check(bool passed, const char *name) {
    ++checks;
    failures += passed ? 0u : 1u;
    printf("%s %u - %s\n", passed ? "ok" : "not ok", checks, name);
    fflush(stdout);
}

static uint64_t now_ns(void) {
    struct timespec now;
    if (clock_gettime(CLOCK_MONOTONIC, &now) == -1) {
        abort();
    }
    return (uint64_t)now.tv_sec * UINT64_C(1000000000) + (uint64_t)now.tv_nsec;
}

static long rpc(int coid, const tb_i2c_rpc_t *msg, size_t size, uint64_t timeout) {
    uint8_t data[TB_I2C_RPC_DATA];
    if (TimerTimeout(CLOCK_MONOTONIC, _NTO_TIMEOUT_SEND | _NTO_TIMEOUT_REPLY, NULL, &timeout, NULL) == -1) {
        return -1;
    }
    return MsgSend(coid, msg, size, data, sizeof(data));
}

static tb_i2c_rpc_t request(uint8_t address) {
    return (tb_i2c_rpc_t){.type = TB_I2C_RPC_TYPE, .version = TB_I2C_RPC_VERSION,
        .bus = 1, .address = address, .stop = 1, .read_len = 1};
}

static void expect_rpc(int coid, tb_i2c_rpc_t *msg, size_t size, int error, const char *label) {
    uint64_t start = now_ns();
    long result = rpc(coid, msg, size, TB_I2C_SEND_TIMEOUT_NS);
    int actual = errno;
    check(result == -1 && actual == error && now_ns() - start < TB_I2C_SEND_TIMEOUT_NS, label);
    if (result != -1 || actual != error) {
        printf("# result=%ld errno=%d expected=%d\n", result, actual, error);
    }
}

static bool pattern(const uint8_t *data, unsigned length, uint8_t address) {
    for (unsigned i = 0; i < length; ++i) {
        if (data[i] != (uint8_t)(i ^ address)) {
            return false;
        }
    }
    return true;
}

static void devctl_checks(bool errors) {
    int fd = open("/dev/i2c1", O_RDWR);
    check(fd != -1, "open /dev/i2c1");
    if (fd == -1) {
        return;
    }
    i2c_driver_info_t info = {0};
    check(devctl(fd, DCMD_I2C_DRIVER_INFO, &info, sizeof(info), NULL) == EOK &&
          info.addr_mode == I2C_ADDRFMT_7BIT && (info.caps & I2C_CAPS_FORCE_STOP) != 0,
          "framework reports 7-bit and combined-transfer capability");
    if (errors) {
        struct { i2c_recv_t header; uint8_t data[4]; } recv = {
            .header = {.slave = {0x45, I2C_ADDRFMT_7BIT}, .len = 4, .stop = 1}, .data = {9, 9, 9, 9}};
        uint64_t start = now_ns();
        int status = devctl(fd, DCMD_I2C_RECV, &recv, sizeof(recv), NULL);
        check(status != EOK && now_ns() - start < TB_I2C_SEND_TIMEOUT_NS,
              "NAK, silence or missing service returns an error within 3 seconds");
        i2c_status_t bus_status = 0;
        check(devctl(fd, DCMD_I2C_STATUS, &bus_status, sizeof(bus_status), NULL) == EOK &&
              (bus_status & I2C_STATUS_NACK) != 0, "failure is a bus NAK");
        (void)close(fd);
        return;
    }
    struct { i2c_send_t header; uint8_t data[513]; } send = {
        .header = {.slave = {0x44, I2C_ADDRFMT_7BIT}, .len = 3, .stop = 1}, .data = {0x24, 0, 0x5a}};
    check(devctl(fd, DCMD_I2C_SEND, &send, sizeof(send.header) + 3u, NULL) == EOK, "DCMD_I2C_SEND");
    struct { i2c_recv_t header; uint8_t data[513]; } recv = {
        .header = {.slave = {0x44, I2C_ADDRFMT_7BIT}, .len = 6, .stop = 1}};
    check(devctl(fd, DCMD_I2C_RECV, &recv, sizeof(recv.header) + 6u, NULL) == EOK &&
          pattern(recv.data, 6, 0x44), "DCMD_I2C_RECV returns exact response bytes");
    struct { i2c_sendrecv_t header; uint8_t data[513]; } both = {
        .header = {.slave = {0x44, I2C_ADDRFMT_7BIT}, .send_len = 2, .recv_len = 6, .stop = 1},
        .data = {0x24, 0}};
    check(devctl(fd, DCMD_I2C_SENDRECV, &both, sizeof(both.header) + 6u, NULL) == EOK &&
          pattern(both.data, 6, 0x44), "DCMD_I2C_SENDRECV returns exact response bytes");
    send.header.len = 512;
    for (unsigned i = 0; i < 512u; ++i) {
        send.data[i] = (uint8_t)i;
    }
    check(devctl(fd, DCMD_I2C_SEND, &send, sizeof(send.header) + 512u, NULL) == EOK, "512-byte SEND");
    recv.header.len = 512;
    check(devctl(fd, DCMD_I2C_RECV, &recv, sizeof(recv.header) + 512u, NULL) == EOK &&
          pattern(recv.data, 512, 0x44), "512-byte RECV");
    both.header.send_len = 512;
    both.header.recv_len = 512;
    memcpy(both.data, send.data, 512);
    check(devctl(fd, DCMD_I2C_SENDRECV, &both, sizeof(both.header) + 512u, NULL) == EOK &&
          pattern(both.data, 512, 0x44), "512-byte combined phases");
    send.header.len = 513;
    check(devctl(fd, DCMD_I2C_SEND, &send, sizeof(send), NULL) != EOK, "513-byte SEND rejected without truncation");
    recv.header.len = 513;
    check(devctl(fd, DCMD_I2C_RECV, &recv, sizeof(recv), NULL) != EOK, "513-byte RECV rejected without truncation");
    both.header.send_len = 513;
    check(devctl(fd, DCMD_I2C_SENDRECV, &both, sizeof(both), NULL) != EOK, "513-byte combined write rejected");
    both.header.send_len = 1;
    both.header.recv_len = 513;
    check(devctl(fd, DCMD_I2C_SENDRECV, &both, sizeof(both), NULL) != EOK, "513-byte combined read rejected");
    send.header.len = 1;
    send.header.slave.fmt = I2C_ADDRFMT_10BIT;
    check(devctl(fd, DCMD_I2C_SEND, &send, sizeof(send.header) + 1u, NULL) != EOK, "10-bit address rejected");
    send.header.slave.fmt = I2C_ADDRFMT_7BIT;
    send.header.slave.addr = 0x180;
    check(devctl(fd, DCMD_I2C_SEND, &send, sizeof(send.header) + 1u, NULL) != EOK, "address checked before narrowing");
    (void)close(fd);
}

static void malformed(int coid) {
    tb_i2c_rpc_t msg = request(0x44);
    expect_rpc(coid, &msg, 1, EBADMSG, "IPC checks type length");
    expect_rpc(coid, &msg, TB_I2C_RPC_HEADER - 1u, EBADMSG, "IPC checks header length");
    msg.write_len = 1;
    expect_rpc(coid, &msg, TB_I2C_RPC_HEADER, EBADMSG, "IPC checks truncated write");
    msg.write_len = 0;
    expect_rpc(coid, &msg, TB_I2C_RPC_HEADER + 1u, EBADMSG, "IPC rejects trailing data");
    msg.read_len = 513;
    expect_rpc(coid, &msg, TB_I2C_RPC_HEADER, EINVAL, "IPC checks read length before use");
    msg.read_len = 1;
    msg.write_len = 513;
    expect_rpc(coid, &msg, TB_I2C_RPC_HEADER, EINVAL, "IPC checks write length before use");
    msg = request(0x80);
    expect_rpc(coid, &msg, TB_I2C_RPC_HEADER, EINVAL, "core begin EINVAL replies within 3 seconds");
    msg = request(0x44);
    msg.bus = 2;
    expect_rpc(coid, &msg, TB_I2C_RPC_HEADER, EINVAL, "IPC rejects wrong bus");
    msg.bus = 1;
    msg.stop = 2;
    expect_rpc(coid, &msg, TB_I2C_RPC_HEADER, EINVAL, "IPC rejects invalid stop");
    msg = request(0x44);
    msg.type = _IO_MAX + 2;
    expect_rpc(coid, &msg, TB_I2C_RPC_HEADER, ENOSYS, "unknown IPC type replies");
    msg.type = _IO_CONNECT;
    expect_rpc(coid, &msg, sizeof(uint16_t), EBADMSG, "short _IO_CONNECT replies");
}

static void *hold(void *argument) {
    atomic_bool *sending = argument;
    int coid = name_open(TB_I2C_SERVICE, 0);
    tb_i2c_rpc_t msg = request(0x46);
    atomic_store(sending, true);
    long result = coid == -1 ? -1 : rpc(coid, &msg, TB_I2C_RPC_HEADER, TB_I2C_SEND_TIMEOUT_NS);
    int error = errno;
    if (coid != -1) {
        (void)name_close(coid);
    }
    return (void *)(uintptr_t)(result == -1 && error == ETIMEDOUT ? 1u : 0u);
}

static bool all_reply_blocked(const pthread_t *threads, atomic_bool *sending, unsigned count) {
    int fd = open("/proc/self/as", O_RDONLY);
    if (fd == -1) {
        perror("open /proc/self/as");
        return false;
    }
    uint64_t deadline = now_ns() + UINT64_C(1000000000);
    bool ready = false;
    do {
        unsigned blocked = 0;
        for (unsigned i = 0; i < count; ++i) {
            procfs_status status = {.tid = (int)threads[i]};
            if (!atomic_load(&sending[i])) {
                continue;
            }
            if (devctl(fd, DCMD_PROC_TIDSTATUS, &status, sizeof(status), NULL) != EOK) {
                (void)close(fd);
                return false;
            }
            blocked += status.state == STATE_REPLY ? 1u : 0u;
        }
        ready = blocked == count;
    } while (!ready && now_ns() < deadline);
    (void)close(fd);
    return ready;
}

static int run_checks(int argc, char **argv) {
    if (argc != 2 && argc != 3) {
        return 2;
    }
    puts("TAP version 13");
    if (strcmp(argv[1], "ok") == 0 || strcmp(argv[1], "error") == 0) {
        devctl_checks(strcmp(argv[1], "error") == 0);
    } else {
        int coid = name_open(TB_I2C_SERVICE, 0);
        check(coid != -1, "name_open handshake");
        if (coid == -1) {
            return 1;
        }
        if (strcmp(argv[1], "malformed") == 0) {
            malformed(coid);
        } else if (strcmp(argv[1], "begin-errors") == 0) {
            const int errors[] = {EINVAL, ENOSPC, EBUSY, EIO};
            for (unsigned i = 0; i < 4u; ++i) {
                tb_i2c_rpc_t msg = request((uint8_t)(0x50u + i));
                uint64_t start = now_ns();
                expect_rpc(coid, &msg, TB_I2C_RPC_HEADER, errors[i], "begin error replies without retry");
                check(now_ns() - start < UINT64_C(1000000000), "begin error returns within 1 second, including EBUSY");
            }
        } else if (strcmp(argv[1], "arm-receiver-error") == 0) {
            tb_i2c_rpc_t msg = request(0x54);
            check(rpc(coid, &msg, TB_I2C_RPC_HEADER, TB_I2C_SEND_TIMEOUT_NS) == EOK,
                  "test receiver will fail on next received message");
        } else if (strcmp(argv[1], "reply-errors") == 0) {
            tb_i2c_rpc_t msg = request(0x55);
            expect_rpc(coid, &msg, TB_I2C_RPC_HEADER, EIO, "MsgReply EIO uses fallback MsgError");
            msg.address = 0x56;
            expect_rpc(coid, &msg, TB_I2C_RPC_HEADER, EIO, "ESRCH injection returns EIO to the test client");
        } else if (strcmp(argv[1], "busy") == 0) {
            tb_i2c_rpc_t msg = request(0x47);
            expect_rpc(coid, &msg, TB_I2C_RPC_HEADER, ENOSPC, "ninth request gets ENOSPC without retry");
        } else if (strcmp(argv[1], "cancel") == 0) {
            for (unsigned i = 0; i < 16u; ++i) {
                tb_i2c_rpc_t msg = request(0x48);
                uint64_t start = now_ns();
                long result = rpc(coid, &msg, TB_I2C_RPC_HEADER, UINT64_C(20000000));
                check(result == -1 && (errno == EINTR || errno == ETIMEDOUT) &&
                      now_ns() - start < UINT64_C(1000000000), "unblock cancels and releases slot before deadline");
            }
        } else if (strcmp(argv[1], "hold") == 0) {
            pthread_t threads[8];
            atomic_bool sending[8];
            for (unsigned i = 0; i < 8u; ++i) {
                atomic_init(&sending[i], false);
            }
            unsigned started = 0;
            for (; started < 8u; ++started) {
                if (pthread_create(&threads[started], NULL, hold, &sending[started]) != EOK) {
                    break;
                }
            }
            check(started == 8u, "eight simultaneous IPC clients started");
            bool blocked = started == 8u && all_reply_blocked(threads, sending, started);
            check(blocked, "all eight request threads are REPLY blocked before deadline");
            if (blocked) {
                tb_i2c_rpc_t msg = request(0x47);
                expect_rpc(coid, &msg, TB_I2C_RPC_HEADER, ENOSPC, "ninth request gets ENOSPC without retry");
            }
            for (unsigned i = 0; i < started; ++i) {
                void *result;
                check(pthread_join(threads[i], &result) == EOK && (uintptr_t)result == 1u,
                      "pending client released by deadline or reset");
            }
        } else if (strcmp(argv[1], "pending") == 0) {
            tb_i2c_rpc_t msg = request(0x49);
            expect_rpc(coid, &msg, TB_I2C_RPC_HEADER, ETIMEDOUT, "reset releases pending IPC client");
        } else {
            (void)name_close(coid);
            return 2;
        }
        (void)name_close(coid);
    }
    printf("1..%u\n", checks);
    return failures == 0 ? 0 : 1;
}

int main(int argc, char **argv) {
    int result = run_checks(argc, argv);
    (void)fflush(stdout);
    if (argc == 3) {
        FILE *status = fopen(argv[2], "w");
        if (status == NULL) {
            perror("open test status file");
            return 2;
        }
        bool written = fprintf(status, "%d\n", result) > 0;
        if (fclose(status) != 0 || !written) {
            return 2;
        }
    }
    return result;
}
