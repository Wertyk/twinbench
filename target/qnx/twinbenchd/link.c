#include "server.h"

#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <netinet/tcp.h>
#include <poll.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <unistd.h>

#define TB_LINK_FRAME_TIMEOUT_NS UINT64_C(2000000000)
/* Allow seconds of host scheduling delay even under QEMU TCG. */
#define TB_LINK_HELLO_TIMEOUT_NS UINT64_C(5000000000)

typedef struct {
    tb_link_frame_t deferred[TB_DEFERRED_CAPACITY];
    size_t deferred_count;
    uint8_t rx[TB_LINK_MAX_FRAME], tx[TB_LINK_MAX_FRAME];
    size_t rx_used, rx_needed, tx_used, tx_sent;
    uint64_t rx_deadline, hello_deadline;
    bool hello;
} tb_connection_t;

static bool hello_expired(const tb_connection_t *connection, uint64_t now) {
    if (connection->hello || now < connection->hello_deadline) {
        return false;
    }
    fprintf(stderr, "TB_LINK_HELLO_TIMEOUT timeout_ns=%llu INCONCLUSIVE session closed\n",
            (unsigned long long)TB_LINK_HELLO_TIMEOUT_NS);
    return true;
}

static bool frame_expired(const tb_connection_t *connection, uint64_t now) {
    if (connection->rx_used == 0 || now < connection->rx_deadline) {
        return false;
    }
    fprintf(stderr, "TB_LINK_FRAME_TIMEOUT received=%zu needed=%zu INCONCLUSIVE\n",
            connection->rx_used, connection->rx_needed);
    return true;
}

static int connect_host(const tb_server_t *server) {
    int fd = socket(AF_INET, SOCK_STREAM, 0);
    if (fd == -1) {
        return -1;
    }
    int enabled = 1;
    if (setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &enabled, sizeof(enabled)) == -1 ||
        setsockopt(fd, SOL_SOCKET, SO_KEEPALIVE, &enabled, sizeof(enabled)) == -1) {
        (void)close(fd);
        return -1;
    }
    struct sockaddr_in address = {.sin_family = AF_INET, .sin_port = htons(server->port)};
    if (inet_pton(AF_INET, server->host, &address.sin_addr) != 1 ||
        fcntl(fd, F_SETFL, O_NONBLOCK) == -1) {
        (void)close(fd);
        return -1;
    }
    if (connect(fd, (struct sockaddr *)&address, sizeof(address)) == -1) {
        if (errno != EINPROGRESS) {
            (void)close(fd);
            return -1;
        }
        struct pollfd item = {.fd = fd, .events = POLLOUT};
        int error = 0;
        socklen_t length = sizeof(error);
        if (poll(&item, 1, 500) <= 0 || getsockopt(fd, SOL_SOCKET, SO_ERROR, &error, &length) == -1 ||
            error != 0) {
            (void)close(fd);
            return -1;
        }
    }
    return fd;
}

static bool receive_core(tb_server_t *server, const tb_link_frame_t *frame) {
    pthread_mutex_lock(&server->mutex);
    if (server->tx_overflow) {
        pthread_mutex_unlock(&server->mutex);
        return false;
    }
    tb_status_t status = tb_link_receive(server->core, frame);
    tb_i2c_reap(server, false);
    bool overflow = server->tx_overflow;
    tb_unlock_core(server);
    if (status != TB_OK) {
        fprintf(stderr, "TB_LINK_RECEIVE status=%u type=%u seq=%u%s\n", status, frame->type,
                frame->seq, status == TB_EPROTO ? " INCONCLUSIVE session closed" : " continuing");
    }
    return status != TB_EPROTO && !overflow;
}

static bool apply_due(tb_server_t *server, tb_connection_t *connection, uint64_t now) {
    while (connection->deferred_count != 0 &&
           connection->deferred[0].t_ns <= now) {
        if (!receive_core(server, &connection->deferred[0])) {
            return false;
        }
        --connection->deferred_count;
        memmove(connection->deferred, connection->deferred + 1,
                connection->deferred_count * sizeof(connection->deferred[0]));
    }
    return true;
}

static bool accept_frame(tb_server_t *server, tb_connection_t *connection,
                         const tb_link_frame_t *frame) {
    uint64_t now = tb_now_ns(server);
    if (!apply_due(server, connection, now)) {
        return false;
    }
    if (connection->hello && frame->type == TB_LINK_GPIO_IN && frame->t_ns > now) {
        size_t index = connection->deferred_count;
        /* Strict comparison preserves arrival order for equal timestamps. */
        while (index != 0 && connection->deferred[index - 1u].t_ns > frame->t_ns) {
            connection->deferred[index] = connection->deferred[index - 1u];
            --index;
        }
        connection->deferred[index] = *frame;
        ++connection->deferred_count;
        return true;
    }
    if (!receive_core(server, frame)) {
        return false;
    }
    if (frame->type == TB_LINK_HELLO) {
        connection->hello = true;
    }
    return true;
}

static bool read_frame(int fd, tb_server_t *server, tb_connection_t *connection) {
    ssize_t count = recv(fd, connection->rx + connection->rx_used,
                         connection->rx_needed - connection->rx_used, 0);
    if (count == -1 && (errno == EINTR || errno == EAGAIN || errno == EWOULDBLOCK)) {
        return true;
    }
    if (count <= 0) {
        return false;
    }
    uint64_t now = tb_now_ns(server);
    if (hello_expired(connection, now)) {
        return false;
    }
    if (connection->rx_used == 0) {
        connection->rx_deadline = now + TB_LINK_FRAME_TIMEOUT_NS;
    } else if (frame_expired(connection, now)) {
        return false;
    }
    connection->rx_used += (size_t)count;
    if (connection->rx_used != connection->rx_needed) {
        return true;
    }
    tb_link_frame_t frame;
    tb_link_error_t error = tb_link_decode(connection->rx, connection->rx_used, &frame);
    if (error == TB_LINK_SHORT && connection->rx_used == TB_LINK_HEADER_SIZE) {
        /* TCP framing only; all validation and payload decoding use tb_link_decode. */
        size_t payload = (size_t)connection->rx[16] | ((size_t)connection->rx[17] << 8u);
        connection->rx_needed = TB_LINK_HEADER_SIZE + payload;
        return true;
    }
    if (error != TB_LINK_OK) {
        fprintf(stderr, "TB_LINK_PROTOCOL codec=%u peer_version=%u INCONCLUSIVE\n",
                error, connection->rx[2]);
        return false;
    }
    connection->rx_used = 0;
    connection->rx_deadline = 0;
    connection->rx_needed = TB_LINK_HEADER_SIZE;
    return accept_frame(server, connection, &frame);
}

static bool prepare_tx(tb_server_t *server, tb_connection_t *connection) {
    pthread_mutex_lock(&server->mutex);
    if (server->tx_overflow) {
        pthread_mutex_unlock(&server->mutex);
        return false;
    }
    if (connection->tx_sent != connection->tx_used) {
        pthread_mutex_unlock(&server->mutex);
        return true;
    }
    tb_link_frame_t frame;
    bool available = false;
    if (server->tx_count != 0) {
        /* Dequeue transfers this older frame to the link thread's transport buffer. */
        frame = server->tx[server->tx_head];
        server->tx_head = (server->tx_head + 1u) % TB_TX_CAPACITY;
        --server->tx_count;
        available = true;
    }
    pthread_mutex_unlock(&server->mutex);
    connection->tx_sent = 0;
    connection->tx_used = 0;
    if (available && tb_link_encode(&frame, connection->tx, sizeof(connection->tx),
                                    &connection->tx_used) != TB_LINK_OK) {
        fprintf(stderr, "TB_LINK_ENCODE INCONCLUSIVE\n");
        return false;
    }
    return true;
}

static bool write_frame(int fd, tb_connection_t *connection) {
    ssize_t count = send(fd, connection->tx + connection->tx_sent,
                         connection->tx_used - connection->tx_sent, MSG_NOSIGNAL);
    int error = errno;
    if (count == -1 && (error == EINTR || error == EAGAIN || error == EWOULDBLOCK)) {
        return true;
    }
    if (count <= 0) {
        return false;
    }
    connection->tx_sent += (size_t)count;
    return true;
}

static int until(uint64_t now, uint64_t deadline) {
    if (deadline <= now) {
        return 0;
    }
    uint64_t delta = deadline - now;
    uint64_t ms = delta / 1000000u + (delta % 1000000u != 0 ? 1u : 0u);
    return ms > INT_MAX ? INT_MAX : (int)ms;
}

static bool drain_wake(tb_server_t *server) {
    uint8_t bytes[256];
    for (;;) {
        ssize_t count = read(server->wake[0], bytes, sizeof(bytes));
        if (count > 0 || (count == -1 && errno == EINTR)) {
            continue;
        }
        return count == -1 && (errno == EAGAIN || errno == EWOULDBLOCK);
    }
}

static void run_connection(int fd, tb_server_t *server, tb_connection_t *connection) {
    for (;;) {
        uint64_t now = tb_now_ns(server);
        pthread_mutex_lock(&server->mutex);
        tb_i2c_expire(server->core);
        tb_i2c_reap(server, false);
        uint64_t deadline = UINT64_MAX;
        bool timed = tb_i2c_next_deadline(server->core, &deadline) == TB_OK;
        tb_unlock_core(server);
        if (hello_expired(connection, now) || frame_expired(connection, now) ||
            !apply_due(server, connection, now) ||
            !prepare_tx(server, connection)) {
            return;
        }
        struct pollfd items[2] = {{.fd = fd}, {.fd = server->wake[0], .events = POLLIN}};
        /* Backpressure prevents overflowing the bounded future-input queue. */
        if (connection->deferred_count < TB_DEFERRED_CAPACITY) {
            items[0].events |= POLLIN;
        }
        if (connection->tx_sent != connection->tx_used) {
            items[0].events |= POLLOUT;
        }
        if (!connection->hello) {
            if (!timed || connection->hello_deadline < deadline) {
                deadline = connection->hello_deadline;
            }
            timed = true;
        }
        if (connection->rx_used != 0) {
            if (!timed || connection->rx_deadline < deadline) {
                deadline = connection->rx_deadline;
            }
            timed = true;
        }
        if (connection->deferred_count != 0) {
            uint64_t due = connection->deferred[0].t_ns;
            if (!timed || due < deadline) {
                deadline = due;
            }
            timed = true;
        }
        int timeout = timed ? until(tb_now_ns(server), deadline) : -1;
        /* The timing thread only queues frames; it never writes the wake pipe.
         * Bound transport/diagnostic latency without putting I/O in that thread. */
        if (server->sensor_count != 0 && (timeout < 0 || timeout > TB_TIMING_TX_POLL_MS)) {
            timeout = TB_TIMING_TX_POLL_MS;
        }
        int ready = poll(items, 2, timeout);
        if (ready == -1) {
            if (errno == EINTR) {
                continue;
            }
            return;
        }
        now = tb_now_ns(server);
        if (hello_expired(connection, now) || frame_expired(connection, now)) {
            return;
        }
        if ((items[0].revents & (POLLERR | POLLHUP | POLLNVAL)) != 0 ||
            (items[1].revents & (POLLERR | POLLHUP | POLLNVAL)) != 0) {
            return;
        }
        if ((items[1].revents & POLLIN) != 0 && !drain_wake(server)) {
            return;
        }
        if ((items[0].revents & POLLIN) != 0 && !read_frame(fd, server, connection)) {
            return;
        }
        if ((items[0].revents & POLLOUT) != 0 && !write_frame(fd, connection)) {
            return;
        }
    }
}

void *tb_link_thread(void *context) {
    tb_server_t *server = context;
    tb_connection_t *connection = calloc(1, sizeof(*connection));
    if (connection == NULL) {
        fprintf(stderr, "TB_LINK_ALLOC INCONCLUSIVE\n");
        return NULL;
    }
    bool connect_reported = false;
    for (;;) {
        int fd = connect_host(server);
        if (fd == -1) {
            if (!connect_reported) {
                fprintf(stderr, "TB_LINK_CONNECT_FAILED INCONCLUSIVE retrying\n");
                connect_reported = true;
            }
            (void)poll(NULL, 0, 250);
            continue;
        }
        connect_reported = false;
        memset(connection, 0, sizeof(*connection));
        connection->rx_needed = TB_LINK_HEADER_SIZE;
        connection->hello_deadline = tb_now_ns(server) + TB_LINK_HELLO_TIMEOUT_NS;
        pthread_mutex_lock(&server->mutex);
        server->connected = true;
        pthread_mutex_unlock(&server->mutex);
        fprintf(stderr, "TB_LINK_CONNECTED\n");
        run_connection(fd, server, connection);
        (void)close(fd);
        memset(connection, 0, sizeof(*connection));
        pthread_mutex_lock(&server->mutex);
        server->connected = false;
        bool overflow = server->tx_overflow;
        uint32_t failed_seq = server->tx_failed_seq;
        uint8_t failed_type = server->tx_failed_type;
        server->tx_overflow = false;
        server->tx_head = 0;
        server->tx_count = 0;
        tb_i2c_reap(server, false);
        tb_link_session_reset(server->core);
        tb_i2c_reap(server, true);
        uint32_t dropped = tb_link_dropped(server->core);
        tb_unlock_core(server);
        if (overflow) {
            fprintf(stderr, "TB_LINK_TX_OVERFLOW dropped=%u first_seq=%u type=%u INCONCLUSIVE\n",
                    dropped, failed_seq, failed_type);
        }
        fprintf(stderr, "TB_LINK_DISCONNECTED dropped=%u INCONCLUSIVE reconnecting\n", dropped);
        (void)poll(NULL, 0, 250);
    }
}
