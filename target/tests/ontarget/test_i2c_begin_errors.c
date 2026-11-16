/* Linker fault injection for the real native IPC receiver, never the product. */
#include "tb_core.h"
#include "../../qnx/i2c_rpc.h"
#include "../../qnx/twinbenchd/server.h"

#include <errno.h>
#include <stdbool.h>
#include <stdarg.h>
#include <stdatomic.h>
#include <stdio.h>
#include <sys/neutrino.h>
#include <unistd.h>

tb_status_t __real_tb_i2c_begin(tb_core_t *, const tb_i2c_request_t *, uint64_t, uint32_t *);
tb_status_t __wrap_tb_i2c_begin(tb_core_t *, const tb_i2c_request_t *, uint64_t, uint32_t *);
rcvid_t __real_MsgReceive(int, void *, size_t, struct _msg_info *);
rcvid_t __wrap_MsgReceive(int, void *, size_t, struct _msg_info *);
void __real_tb_unlock_core(tb_server_t *);
void __wrap_tb_unlock_core(tb_server_t *);
int __real_pthread_mutex_lock(pthread_mutex_t *);
int __wrap_pthread_mutex_lock(pthread_mutex_t *);
int __real_pthread_mutex_unlock(pthread_mutex_t *);
int __wrap_pthread_mutex_unlock(pthread_mutex_t *);
ssize_t __real_write(int, const void *, size_t);
ssize_t __wrap_write(int, const void *, size_t);
int __wrap_fprintf(FILE *, const char *, ...);
int __real_MsgReply(rcvid_t, long, const void *, size_t);
int __wrap_MsgReply(rcvid_t, long, const void *, size_t);
int __real_MsgError(rcvid_t, int);
int __wrap_MsgError(rcvid_t, int);

static _Atomic(tb_server_t *) test_server;
static _Thread_local bool core_locked;

static void external_operation(const char *operation) {
    if (core_locked) {
        /* Test-only marker; the live runner rejects it. */
        printf("TB_TEST_MUTEX_HELD op=%s\n", operation);
        fflush(stdout);
    }
}

void __wrap_tb_unlock_core(tb_server_t *server) {
    atomic_store(&test_server, server);
    core_locked = true;
    __real_tb_unlock_core(server);
}

int __wrap_pthread_mutex_lock(pthread_mutex_t *mutex) {
    int result = __real_pthread_mutex_lock(mutex);
    tb_server_t *server = atomic_load(&test_server);
    if (result == EOK && server != NULL && mutex == &server->mutex) {
        core_locked = true;
    }
    return result;
}

int __wrap_pthread_mutex_unlock(pthread_mutex_t *mutex) {
    int result = __real_pthread_mutex_unlock(mutex);
    tb_server_t *server = atomic_load(&test_server);
    if (result == EOK && server != NULL && mutex == &server->mutex) {
        core_locked = false;
    }
    return result;
}

ssize_t __wrap_write(int fd, const void *data, size_t size) {
    external_operation("write");
    return __real_write(fd, data, size);
}

int __wrap_fprintf(FILE *file, const char *format, ...) {
    external_operation("fprintf");
    va_list arguments;
    va_start(arguments, format);
    int result = vfprintf(file, format, arguments);
    va_end(arguments);
    return result;
}

int __wrap_MsgReply(rcvid_t rcvid, long status, const void *data, size_t size) {
    external_operation("MsgReply");
    if (status == 1 && size == 1 && data != NULL) {
        uint8_t value = *(const uint8_t *)data;
        if (value == 0x55) {
            errno = EIO;
            return -1;
        }
        if (value == 0x56) {
            /* Release the test sender, then emulate a dead client's reply error. */
            (void)__real_MsgError(rcvid, EIO);
            errno = ESRCH;
            return -1;
        }
    }
    return __real_MsgReply(rcvid, status, data, size);
}

int __wrap_MsgError(rcvid_t rcvid, int error) {
    external_operation("MsgError");
    return __real_MsgError(rcvid, error);
}

rcvid_t __wrap_MsgReceive(int chid, void *message, size_t size, struct _msg_info *info) {
    static bool fail_receive;
    for (;;) {
        rcvid_t rcvid = __real_MsgReceive(chid, message, size, info);
        if (rcvid <= 0 || info == NULL || info->msglen < (int)sizeof(uint16_t)) {
            return rcvid;
        }
        const tb_i2c_rpc_t *msg = message;
        if (fail_receive) {
            fprintf(stderr, "TB_TEST_RECEIVE_FAILURE type=%u\n", msg->type);
            errno = EIO;
            return -1;
        }
        if (msg->type == TB_I2C_RPC_TYPE && info->msglen >= (int)TB_I2C_RPC_HEADER &&
            info->srcmsglen == (int)TB_I2C_RPC_HEADER && msg->address == 0x54) {
            fail_receive = true;
            if (MsgReply(rcvid, EOK, NULL, 0) == -1) {
                errno = EIO;
                return -1;
            }
            continue;
        }
        return rcvid;
    }
}

tb_status_t __wrap_tb_i2c_begin(tb_core_t *core, const tb_i2c_request_t *request,
                               uint64_t deadline, uint32_t *seq) {
    switch (request->address) {
        case 0x50: return TB_EINVAL;
        case 0x51: return TB_ENOSPC;
        case 0x52: return TB_EBUSY;
        case 0x53: return TB_EIO;
        default: return __real_tb_i2c_begin(core, request, deadline, seq);
    }
}
