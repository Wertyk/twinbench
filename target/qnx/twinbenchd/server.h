#ifndef TB_SERVER_H
#define TB_SERVER_H

#include "tb_core.h"

typedef struct tb_ocb tb_ocb_t;
#define IOFUNC_OCB_T tb_ocb_t
#include <sys/iofunc.h>
#include <sys/dispatch.h>
#include <pthread.h>
#include <stdbool.h>
#include <signal.h>
#include <stdatomic.h>

/* Above the ordinary priority-10 resmgr/link/I2C threads: an echo deadline
 * must not wait for transport work. The PI core mutex bounds inversion. */
#define TB_TIMING_PRIORITY 30
enum { TB_TIMING_ANY_WORK = 1, TB_TIMING_FALL = 2 };
/* Fall-only guard from the coarse-wait calibration.
 * Later distributions and missed windows are published in guide/timing.md. */
#define TB_TIMING_SPIN_GUARD_NS UINT64_C(3500000)
_Static_assert(ATOMIC_LONG_LOCK_FREE == 2 && ATOMIC_LLONG_LOCK_FREE == 2 && ATOMIC_INT_LOCK_FREE == 2,
               "Timing deadline publication must not acquire a hidden lock");
#define TB_SERVICE_PRIORITY 10
#define TB_TIMING_TX_POLL_MS 1

#define TB_TX_CAPACITY 128u
#define TB_DEFERRED_CAPACITY 128u
_Static_assert(TB_TX_CAPACITY >= 57u, "The HELLO snapshot must fit in the TX queue");

typedef struct {
    bool active;
    int delivery_errno;
    uint32_t owner;
    rcvid_t rcvid;
    struct sigevent event;
} tb_native_event_t;

typedef struct {
    bool active;
    uint32_t seq;
    rcvid_t rcvid;
    int scoid;
} tb_i2c_waiter_t;

#define TB_I2C_DIAG_CAPACITY (2u * TB_I2C_MAX_PENDING)
enum { TB_I2C_DIAG_TAKE = 1, TB_I2C_DIAG_CANCEL, TB_I2C_DIAG_ABANDONED, TB_I2C_DIAG_BATCH_FULL };
typedef struct { uint8_t code; uint32_t seq; int value; } tb_i2c_diag_t;
typedef struct {
    rcvid_t rcvid;
    int error;
    tb_i2c_response_t response;
} tb_i2c_reply_t;
typedef struct {
    tb_i2c_diag_t diagnostics[TB_I2C_DIAG_CAPACITY];
    tb_i2c_reply_t replies[TB_I2C_MAX_PENDING];
    size_t diagnostic_count, reply_count, diagnostic_dropped;
} tb_i2c_batch_t;

typedef struct {
    pthread_mutex_t mutex;
    pthread_cond_t timing_changed;
    size_t sensor_count;
    unsigned cpu_count;
    _Atomic uint64_t timing_deadline, timing_fall_deadline;
    _Atomic unsigned timing_pending;
    _Atomic int timing_error;
    int wake[2];
    bool wake_pending;
    name_attach_t *i2c_attach;
    tb_i2c_waiter_t i2c[TB_I2C_MAX_PENDING];
    tb_i2c_batch_t i2c_batch;
    tb_core_storage_t storage;
    tb_core_t *core;
    tb_native_event_t events[TB_GPIO_COUNT];
    tb_link_frame_t tx[TB_TX_CAPACITY];
    size_t tx_head, tx_count;
    bool connected, tx_overflow;
    uint32_t tx_failed_seq;
    uint8_t tx_failed_type;
    uint32_t next_owner;
    const char *host;
    uint16_t port;
} tb_server_t;

typedef struct {
    iofunc_attr_t attr;
    tb_server_t *server;
    int node;
} tb_node_t;

struct tb_ocb {
    iofunc_ocb_t base;
    tb_server_t *server;
    uint32_t owner;
    int node;
};

uint64_t tb_now_ns(void *context);
int tb_server_init(tb_server_t *server);
int tb_native_errno(tb_status_t status);
int tb_reply(resmgr_context_t *ctp, long status, const void *data, size_t size);
bool tb_message_has(const resmgr_context_t *ctp, size_t size);
void tb_remove_owner(tb_server_t *server, uint32_t owner);
/* Claim bounded work under the core mutex, then wake/reply/log after unlock. */
void tb_unlock_core(tb_server_t *server);
/* Reply after releasing the PI mutex and before timing/TX notifications. */
int tb_unlock_core_reply(tb_server_t *server, resmgr_context_t *ctp,
                         const void *data, size_t size);
tb_ocb_t *tb_ocb_alloc(resmgr_context_t *ctp, iofunc_attr_t *attr);
void tb_ocb_free(tb_ocb_t *ocb);
int tb_io_open(resmgr_context_t *ctp, io_open_t *msg, iofunc_attr_t *attr, void *extra);
int tb_io_msg(resmgr_context_t *ctp, io_msg_t *msg, tb_ocb_t *ocb);
int tb_io_read(resmgr_context_t *ctp, io_read_t *msg, tb_ocb_t *ocb);
int tb_io_unblock(resmgr_context_t *ctp, io_pulse_t *msg, tb_ocb_t *ocb);
/* The caller holds the PI core mutex. No clock or external work. */
unsigned tb_timing_deadlines(tb_server_t *server, uint64_t *deadline, uint64_t *fall);
void *tb_timing_thread(void *context);
void *tb_link_thread(void *context);
void tb_link_wake(tb_server_t *server);
/* The held core mutex protects I2C state and transfers exclusive reply ownership. */
void tb_i2c_reap(tb_server_t *server, bool abandoned);
void tb_i2c_flush(const tb_i2c_batch_t *batch);
void *tb_i2c_thread(void *context);

#endif
