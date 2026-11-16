#include "server.h"
#include "../i2c_rpc.h"

#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static void reply_error(rcvid_t rcvid, int error) {
    if (MsgError(rcvid, error) == -1 && errno != ESRCH) {
        fprintf(stderr, "TB_I2C_REPLY_FAILED errno=%d INCONCLUSIVE\n", errno);
    }
}

static void reply_success(rcvid_t rcvid, long status, const void *data, size_t size) {
    if (MsgReply(rcvid, status, data, size) == -1 && errno != ESRCH) {
        fprintf(stderr, "TB_I2C_REPLY_FAILED errno=%d INCONCLUSIVE\n", errno);
        reply_error(rcvid, EIO);
    }
}

static void diagnostic(tb_server_t *server, uint8_t code, uint32_t seq, int value) {
    tb_i2c_batch_t *batch = &server->i2c_batch;
    if (batch->diagnostic_count < TB_I2C_DIAG_CAPACITY) {
        batch->diagnostics[batch->diagnostic_count++] = (tb_i2c_diag_t){code, seq, value};
    } else if (batch->diagnostic_dropped != SIZE_MAX) {
        ++batch->diagnostic_dropped;
    }
}

void tb_i2c_flush(const tb_i2c_batch_t *batch) {
    for (size_t i = 0; i < batch->reply_count; ++i) {
        const tb_i2c_reply_t *reply = &batch->replies[i];
        if (reply->error != EOK) {
            reply_error(reply->rcvid, reply->error);
        } else {
            reply_success(reply->rcvid, reply->response.read_len, reply->response.data, reply->response.read_len);
        }
    }
    for (size_t i = 0; i < batch->diagnostic_count; ++i) {
        const tb_i2c_diag_t *item = &batch->diagnostics[i];
        switch (item->code) {
            case TB_I2C_DIAG_TAKE:
                fprintf(stderr, "TB_I2C_TAKE_FAILED seq=%u status=%d INCONCLUSIVE\n", item->seq, item->value);
                break;
            case TB_I2C_DIAG_CANCEL:
                fprintf(stderr, "TB_I2C_CANCEL_FAILED seq=%u status=%d INCONCLUSIVE\n", item->seq, item->value);
                break;
            case TB_I2C_DIAG_ABANDONED:
                fprintf(stderr, "TB_I2C_ABANDONED seq=%u INCONCLUSIVE\n", item->seq);
                break;
            default:
                fprintf(stderr, "TB_I2C_BATCH_FULL seq=%u INCONCLUSIVE\n", item->seq);
                break;
        }
    }
    if (batch->diagnostic_dropped != 0) {
        fprintf(stderr, "TB_I2C_DIAG_OVERFLOW dropped=%zu INCONCLUSIVE\n", batch->diagnostic_dropped);
    }
}

void tb_i2c_reap(tb_server_t *server, bool abandoned) {
    for (size_t i = 0; i < TB_I2C_MAX_PENDING; ++i) {
        tb_i2c_waiter_t *waiter = &server->i2c[i];
        if (!waiter->active) {
            continue;
        }
        tb_i2c_batch_t *batch = &server->i2c_batch;
        if (batch->reply_count == TB_I2C_MAX_PENDING) {
            diagnostic(server, TB_I2C_DIAG_BATCH_FULL, waiter->seq, 0);
            server->wake_pending = true;
            return;
        }
        tb_i2c_response_t response = {0};
        tb_status_t status = tb_i2c_take(server->core, waiter->seq, &response);
        if (status == TB_EAGAIN) {
            continue;
        }
        /* Removal transfers exclusive rcvid ownership to the post-unlock batch.
         * Unblock/disconnect cannot issue a competing reply after this point. */
        waiter->active = false;
        tb_i2c_reply_t *reply = &batch->replies[batch->reply_count++];
        *reply = (tb_i2c_reply_t){.rcvid = waiter->rcvid, .response = response};
        if (status != TB_OK) {
            diagnostic(server, TB_I2C_DIAG_TAKE, waiter->seq, status);
            reply->error = EIO;
        } else if (response.status != TB_I2C_OK) {
            if (abandoned) {
                diagnostic(server, TB_I2C_DIAG_ABANDONED, waiter->seq, 0);
            }
            reply->error = response.status == TB_I2C_NAK ? ENXIO : ETIMEDOUT;
        }
    }
}

static void cancel_waiter(tb_server_t *server, tb_i2c_waiter_t *waiter) {
    waiter->active = false;
    tb_status_t status = tb_i2c_cancel(server->core, waiter->seq);
    if (status != TB_OK) {
        diagnostic(server, TB_I2C_DIAG_CANCEL, waiter->seq, status);
    }
}

static bool tb_i2c_unblock(tb_server_t *server, rcvid_t rcvid) {
    struct _msg_info info;
    if (MsgInfo(rcvid, &info) == -1) {
        if (errno != ESRCH) {
            fprintf(stderr, "TB_I2C_UNBLOCK_INFO_FAILED errno=%d INCONCLUSIVE\n", errno);
        }
        return false;
    }
    bool found = false;
    pthread_mutex_lock(&server->mutex);
    for (size_t i = 0; i < TB_I2C_MAX_PENDING; ++i) {
        tb_i2c_waiter_t *waiter = &server->i2c[i];
        if (waiter->active && waiter->rcvid == rcvid) {
            if ((info.flags & _NTO_MI_UNBLOCK_REQ) != 0 && info.scoid == waiter->scoid) {
                cancel_waiter(server, waiter);
                found = true;
            }
            break;
        }
    }
    tb_unlock_core(server);
    if (found) {
        reply_error(rcvid, EINTR);
    }
    return found;
}

static void disconnect_client(tb_server_t *server, int scoid) {
    /* Defense in depth after unblock; this fallback is not isolated by the live test. */
    pthread_mutex_lock(&server->mutex);
    for (size_t i = 0; i < TB_I2C_MAX_PENDING; ++i) {
        if (server->i2c[i].active && server->i2c[i].scoid == scoid) {
            cancel_waiter(server, &server->i2c[i]);
        }
    }
    tb_unlock_core(server);
    /* This receiver does not accept another message until detach completes. */
    if (ConnectDetach(scoid) == -1) {
        fprintf(stderr, "TB_I2C_DETACH_FAILED errno=%d INCONCLUSIVE\n", errno);
    }
}

static void request(tb_server_t *server, rcvid_t rcvid, const struct _msg_info *info,
                    const tb_i2c_rpc_t *msg) {
    if (info->srcmsglen < (int)TB_I2C_RPC_HEADER || info->msglen < (int)TB_I2C_RPC_HEADER) {
        reply_error(rcvid, EBADMSG);
        return;
    }
    if (msg->version != TB_I2C_RPC_VERSION || msg->reserved != 0 || msg->bus != 1 ||
        msg->write_len > TB_I2C_RPC_DATA || msg->read_len > TB_I2C_RPC_DATA) {
        reply_error(rcvid, EINVAL);
        return;
    }
    size_t size = TB_I2C_RPC_HEADER + msg->write_len;
    if ((size_t)info->srcmsglen != size || info->msglen < 0 || (size_t)info->msglen < size) {
        reply_error(rcvid, EBADMSG);
        return;
    }
    tb_i2c_request_t transfer = {.bus = msg->bus, .address = msg->address, .stop = msg->stop,
        .write_len = msg->write_len, .read_len = msg->read_len};
    memcpy(transfer.data, msg->data, msg->write_len);
    pthread_mutex_lock(&server->mutex);
    tb_i2c_waiter_t *waiter = NULL;
    for (size_t i = 0; i < TB_I2C_MAX_PENDING; ++i) {
        if (!server->i2c[i].active) {
            waiter = &server->i2c[i];
            break;
        }
    }
    uint64_t now = tb_now_ns(server);
    uint32_t seq;
    tb_status_t status = TB_ENOSPC;
    if (now > UINT64_MAX - TB_I2C_TIMEOUT_NS) {
        status = TB_EINVAL;
    } else if (waiter != NULL) {
        /* EBUSY does not advance seq: never retry begin here. */
        status = tb_i2c_begin(server->core, &transfer, now + TB_I2C_TIMEOUT_NS, &seq);
    }
    if (status == TB_OK) {
        *waiter = (tb_i2c_waiter_t){true, seq, rcvid, info->scoid};
        server->wake_pending = true;
    }
    tb_unlock_core(server);
    if (status != TB_OK) {
        reply_error(rcvid, tb_native_errno(status));
    }
}

void *tb_i2c_thread(void *context) {
    tb_server_t *server = context;
    union {
        uint16_t type;
        struct _pulse pulse;
        struct _io_connect connect;
        tb_i2c_rpc_t rpc;
    } msg;
    for (;;) {
        struct _msg_info info;
        rcvid_t rcvid = MsgReceive(server->i2c_attach->chid, &msg, sizeof(msg), &info);
        if (rcvid == -1) {
            if (errno == EINTR) {
                continue;
            }
            fprintf(stderr, "TB_I2C_RECEIVE_FAILED errno=%d INCONCLUSIVE exiting\n", errno);
            /* Observed locally: exit removes the channel, REPLY gets ESRCH, later name_open gets ENOENT. */
            exit(EXIT_FAILURE);
        }
        if (rcvid == 0) {
            if (msg.pulse.code == _PULSE_CODE_DISCONNECT) {
                disconnect_client(server, msg.pulse.scoid);
            } else if (msg.pulse.code == _PULSE_CODE_UNBLOCK) {
                /* QNX 8 rcvid_t is 64-bit. Do not narrow sival_long. */
                (void)tb_i2c_unblock(server, (rcvid_t)msg.pulse.value.sival_long);
            }
            continue;
        }
        if (info.srcmsglen < (int)sizeof(msg.type) || info.msglen < (int)sizeof(msg.type)) {
            reply_error(rcvid, EBADMSG);
        } else if (msg.type == _IO_CONNECT) {
            if (info.srcmsglen < (int)offsetof(struct _io_connect, path) ||
                info.msglen < (int)offsetof(struct _io_connect, path)) {
                reply_error(rcvid, EBADMSG);
            } else if (msg.connect.subtype != _IO_CONNECT_OPEN) {
                reply_error(rcvid, ENOSYS);
            } else {
                reply_success(rcvid, EOK, NULL, 0);
            }
        } else if (msg.type == TB_I2C_RPC_TYPE) {
            request(server, rcvid, &info, &msg.rpc);
        } else {
            reply_error(rcvid, ENOSYS);
        }
    }
}
