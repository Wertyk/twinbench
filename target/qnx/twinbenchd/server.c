#include "server.h"

#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/neutrino.h>
#include <sys/syspage.h>
#include <time.h>
#include <unistd.h>

uint64_t tb_now_ns(void *context) {
    (void)context;
    struct timespec now;
    if (clock_gettime(CLOCK_MONOTONIC, &now) == -1) {
        abort();
    }
    return (uint64_t)now.tv_sec * UINT64_C(1000000000) + (uint64_t)now.tv_nsec;
}

static tb_status_t deliver_event(void *context, const tb_event_t *event) {
    tb_server_t *server = context;
    tb_native_event_t *native = &server->events[event->pin];
    if (!native->active || native->delivery_errno != 0 || native->owner != event->owner ||
        event->token != (uint64_t)event->pin + 1u) {
        return TB_EIO;
    }
    /* Registered events retain the client's pulse code/value and secure handle.
     * MsgDeliverEvent is a nonblocking kernel call, deliberately under the core mutex. */
    if (MsgDeliverEvent(native->rcvid, &native->event) == -1) {
        int error = errno;
        for (size_t i = 0; i < TB_GPIO_COUNT; ++i) {
            if (server->events[i].active && server->events[i].owner == event->owner) {
                server->events[i].delivery_errno = error;
            }
        }
        return TB_EIO;
    }
    return TB_OK;
}

static tb_status_t link_send(void *context, const tb_link_frame_t *frame) {
    tb_server_t *server = context;
    if (!server->connected || server->tx_overflow) {
        return TB_EIO;
    }
    if (server->tx_count == TB_TX_CAPACITY) {
        server->tx_overflow = true;
        server->tx_failed_seq = frame->seq;
        server->tx_failed_type = frame->type;
        server->wake_pending = true;
        return TB_EIO;
    }
    size_t tail = (server->tx_head + server->tx_count) % TB_TX_CAPACITY;
    server->tx[tail] = *frame;
    ++server->tx_count;
    server->wake_pending = true;
    return TB_OK;
}

void tb_link_wake(tb_server_t *server) {
    const uint8_t byte = 1;
    ssize_t count;
    do {
        count = write(server->wake[1], &byte, sizeof(byte));
    } while (count == -1 && errno == EINTR);
    /* A full nonblocking pipe already has a pending wakeup. */
    if (count != 1 && !(count == -1 && (errno == EAGAIN || errno == EWOULDBLOCK))) {
        fprintf(stderr, "TB_LINK_WAKE_FAILED errno=%d INCONCLUSIVE exiting\n", errno);
        exit(EXIT_FAILURE);
    }
}

int tb_server_init(tb_server_t *server) {
    memset(server, 0, sizeof(*server));
    pthread_mutexattr_t attr;
    int error = pthread_mutexattr_init(&attr);
    if (error != EOK) {
        return error;
    }
    if (pipe(server->wake) == -1) {
        return errno;
    }
    for (size_t i = 0; i < 2u; ++i) {
        if (fcntl(server->wake[i], F_SETFL, O_NONBLOCK) == -1) {
            return errno;
        }
    }
    error = pthread_mutexattr_setprotocol(&attr, PTHREAD_PRIO_INHERIT);
    if (error == EOK) {
        error = pthread_mutex_init(&server->mutex, &attr);
    }
    (void)pthread_mutexattr_destroy(&attr);
    if (error != EOK) {
        return error;
    }
    pthread_condattr_t condition_attr;
    error = pthread_condattr_init(&condition_attr);
    if (error != EOK) return error;
    error = pthread_condattr_setclock(&condition_attr, CLOCK_MONOTONIC);
    if (error == EOK) error = pthread_cond_init(&server->timing_changed, &condition_attr);
    (void)pthread_condattr_destroy(&condition_attr);
    if (error != EOK) return error;
    server->timing_deadline = server->timing_fall_deadline = UINT64_MAX;
    server->cpu_count = _syspage_ptr->num_cpu;
    server->next_owner = 1;
    tb_ports_t ports = {server, tb_now_ns, deliver_event, link_send};
    return tb_native_errno(tb_core_init(&server->storage, &ports, &server->core));
}

int tb_native_errno(tb_status_t status) {
    switch (status) {
        case TB_OK: return EOK;
        case TB_EINVAL: return EINVAL;
        case TB_EBUSY: return EBUSY;
        case TB_ENOSPC: return ENOSPC;
        case TB_ENOENT: return ENOENT;
        case TB_EIO: return EIO;
        case TB_ETIMEOUT: return ETIMEDOUT;
        case TB_EPROTO: return EPROTO;
        case TB_EAGAIN: return EAGAIN;
        case TB_ENOTSUP: return ENOTSUP;
        default: return EIO;
    }
}

int tb_reply(resmgr_context_t *ctp, long status, const void *data, size_t size) {
    if (MsgReply(ctp->rcvid, status, data, size) == -1) {
        int error = errno;
        if (error == ESRCH) {
            return _RESMGR_NOREPLY;
        }
        fprintf(stderr, "TB_MSG_REPLY_FAILED errno=%d INCONCLUSIVE\n", error);
        if (MsgError(ctp->rcvid, EIO) == -1 && errno != ESRCH) {
            fprintf(stderr, "TB_MSG_ERROR_FAILED errno=%d INCONCLUSIVE\n", errno);
        }
    }
    return _RESMGR_NOREPLY;
}

void tb_remove_owner(tb_server_t *server, uint32_t owner) {
    tb_event_remove_owner(server->core, owner);
    for (size_t i = 0; i < TB_GPIO_COUNT; ++i) {
        if (server->events[i].active && server->events[i].owner == owner) {
            memset(&server->events[i], 0, sizeof(server->events[i]));
        }
    }
}

typedef struct { uint32_t owner; int error; } tb_delivery_failure_t;

static size_t tb_reap_failed_events(tb_server_t *server, tb_delivery_failure_t *failures) {
    size_t count = 0;
    for (size_t i = 0; i < TB_GPIO_COUNT; ++i) {
        if (server->events[i].active && server->events[i].delivery_errno != 0) {
            uint32_t owner = server->events[i].owner;
            failures[count++] = (tb_delivery_failure_t){owner, server->events[i].delivery_errno};
            tb_remove_owner(server, owner);
        }
    }
    return count;
}

static int unlock_core(tb_server_t *server, resmgr_context_t *reply,
                       const void *data, size_t size) {
    bool timing_changed = false;
    tb_delivery_failure_t failures[TB_GPIO_COUNT];
    size_t count = tb_reap_failed_events(server, failures);
    tb_i2c_batch_t batch;
    batch.diagnostic_count = server->i2c_batch.diagnostic_count;
    batch.reply_count = server->i2c_batch.reply_count;
    batch.diagnostic_dropped = server->i2c_batch.diagnostic_dropped;
    memcpy(batch.diagnostics, server->i2c_batch.diagnostics,
           batch.diagnostic_count * sizeof(batch.diagnostics[0]));
    memcpy(batch.replies, server->i2c_batch.replies, batch.reply_count * sizeof(batch.replies[0]));
    server->i2c_batch.diagnostic_count = 0;
    server->i2c_batch.reply_count = 0;
    server->i2c_batch.diagnostic_dropped = 0;
    if (server->sensor_count != 0) {
        uint64_t deadline = UINT64_MAX, fall = UINT64_MAX;
        unsigned pending = tb_timing_deadlines(server, &deadline, &fall);
        if (deadline != server->timing_deadline || fall != server->timing_fall_deadline ||
            pending != server->timing_pending) {
            server->timing_deadline = deadline;
            server->timing_fall_deadline = fall;
            server->timing_pending = pending;
            timing_changed = true;
        }
    }
    int timing_error = server->timing_error;
    bool wake = server->wake_pending;
    server->wake_pending = false;
    pthread_mutex_unlock(&server->mutex);
    /* Complete the trigger write before either external wake can preempt it. */
    int response = reply != NULL ? tb_reply(reply, EOK, data, size) : EOK;
    if (timing_changed) {
        pthread_mutex_lock(&server->mutex);
        int error = pthread_cond_signal(&server->timing_changed);
        if (error != EOK) server->timing_error = error;
        pthread_mutex_unlock(&server->mutex);
        if (error != EOK) timing_error = error;
    }
    if (timing_error != EOK) {
        fprintf(stderr, "TB_TIMING_FAILED error=%d INCONCLUSIVE exiting\n", timing_error);
        exit(EXIT_FAILURE);
    }
    if (wake) {
        tb_link_wake(server);
    }
    tb_i2c_flush(&batch);
    for (size_t i = 0; i < count; ++i) {
        fprintf(stderr, "TB_EVENT_DELIVERY_FAILED owner=%u errno=%d subscriptions removed\n",
                failures[i].owner, failures[i].error);
    }
    return response;
}

void tb_unlock_core(tb_server_t *server) {
    (void)unlock_core(server, NULL, NULL, 0);
}

int tb_unlock_core_reply(tb_server_t *server, resmgr_context_t *ctp,
                         const void *data, size_t size) {
    return unlock_core(server, ctp, data, size);
}

tb_ocb_t *tb_ocb_alloc(resmgr_context_t *ctp, iofunc_attr_t *attr) {
    (void)ctp;
    tb_node_t *node = (tb_node_t *)attr;
    tb_ocb_t *ocb = calloc(1, sizeof(*ocb));
    if (ocb == NULL) {
        return NULL;
    }
    tb_server_t *server = node->server;
    pthread_mutex_lock(&server->mutex);
    if (server->next_owner == 0) {
        pthread_mutex_unlock(&server->mutex);
        free(ocb);
        errno = ENOSPC;
        return NULL;
    }
    ocb->owner = server->next_owner++;
    pthread_mutex_unlock(&server->mutex);
    ocb->server = server;
    ocb->node = node->node;
    return ocb;
}

void tb_ocb_free(tb_ocb_t *ocb) {
    pthread_mutex_lock(&ocb->server->mutex);
    tb_remove_owner(ocb->server, ocb->owner);
    pthread_mutex_unlock(&ocb->server->mutex);
    free(ocb);
}

int tb_io_unblock(resmgr_context_t *ctp, io_pulse_t *msg, tb_ocb_t *ocb) {
    (void)msg;
    (void)ocb;
    /* The dispatcher supplies the rcvid for this kernel unblock pulse. */
    struct _msg_info info;
    if (MsgInfo(ctp->rcvid, &info) == -1) {
        if (errno != ESRCH) {
            fprintf(stderr, "TB_UNBLOCK_INFO_FAILED errno=%d INCONCLUSIVE\n", errno);
        }
    } else if ((info.flags & _NTO_MI_UNBLOCK_REQ) != 0 && MsgError(ctp->rcvid, EINTR) == -1) {
        fprintf(stderr, "TB_UNBLOCK_REPLY_FAILED errno=%d INCONCLUSIVE\n", errno);
    }
    return _RESMGR_NOREPLY;
}

bool tb_message_has(const resmgr_context_t *ctp, size_t size) {
    return ctp->info.msglen >= 0 && ctp->info.srcmsglen >= 0 &&
        (size_t)ctp->info.msglen >= ctp->offset && (size_t)ctp->info.srcmsglen >= ctp->offset &&
        (size_t)ctp->info.msglen - ctp->offset >= size &&
        (size_t)ctp->info.srcmsglen - ctp->offset >= size;
}

int tb_io_open(resmgr_context_t *ctp, io_open_t *msg, iofunc_attr_t *attr, void *extra) {
    size_t header_size = offsetof(struct _io_connect, path);
    if (!tb_message_has(ctp, header_size)) {
        return EBADMSG;
    }
    size_t path_size = msg->connect.path_len;
    if (path_size == 0 || !tb_message_has(ctp, header_size + path_size) ||
        msg->connect.path[path_size - 1u] != '\0') {
        return EBADMSG;
    }
    if (msg->connect.path[0] != '\0') {
        return ENOENT;
    }
    return iofunc_open_default(ctp, msg, attr, extra);
}

int tb_io_read(resmgr_context_t *ctp, io_read_t *msg, tb_ocb_t *ocb) {
    /* Defense in depth: QNX 8 also rejects a short read in the dispatch layer. */
    if (!tb_message_has(ctp, sizeof(msg->i))) {
        return EBADMSG;
    }
    int error = iofunc_read_verify(ctp, msg, &ocb->base, NULL);
    if (error != EOK) {
        return error;
    }
    unsigned xtype = msg->i.xtype & _IO_XTYPE_MASK;
    if (xtype != _IO_XTYPE_NONE && xtype != _IO_XTYPE_READDIR) {
        return ENOSYS;
    }
    if (ocb->node != -1) {
        return ENOSYS;
    }
    if (ocb->base.offset < 0) {
        return EINVAL;
    }
    if (msg->i.nbytes == 0) {
        return tb_reply(ctp, 0, NULL, 0);
    }
    union { max_align_t alignment; char bytes[2048]; } buffer;
    size_t used = 0;
    while (ocb->base.offset < (off_t)(TB_GPIO_COUNT + 1u)) {
        char name[16];
        if (ocb->base.offset == (off_t)TB_GPIO_COUNT) {
            (void)snprintf(name, sizeof(name), "msg");
        } else {
            (void)snprintf(name, sizeof(name), "%u", (unsigned)ocb->base.offset);
        }
        size_t size = (offsetof(struct dirent, d_name) + strlen(name) + 1u + 7u) & ~(size_t)7u;
        if (used + size > sizeof(buffer.bytes) || used + size > msg->i.nbytes) {
            if (used == 0) {
                return EINVAL;
            }
            break;
        }
        struct dirent *entry = (struct dirent *)(void *)(buffer.bytes + used);
        memset(entry, 0, size);
        entry->d_ino = (ino_t)(ocb->base.offset + 1);
        entry->d_offset = ocb->base.offset + 1;
        entry->d_reclen = (int16_t)size;
        entry->d_namelen = (int16_t)strlen(name);
        memcpy(entry->d_name, name, strlen(name) + 1u);
        used += size;
        ++ocb->base.offset;
    }
    return tb_reply(ctp, (long)used, buffer.bytes, used);
}
