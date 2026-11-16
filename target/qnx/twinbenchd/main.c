#include "server.h"
#include "../i2c_rpc.h"

#include <arpa/inet.h>
#include <errno.h>
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>

int main(int argc, char **argv) {
    if (signal(SIGPIPE, SIG_IGN) == SIG_ERR) {
        perror("TB_SIGPIPE");
        return EXIT_FAILURE;
    }
    if (argc < 3) {
        fprintf(stderr, "Usage: twinbenchd HOST_IPV4 PORT [--hcsr04 TRIGGER:ECHO]...\n");
        return EXIT_FAILURE;
    }
    char *end;
    errno = 0;
    unsigned long port = strtoul(argv[2], &end, 10);
    if (errno != 0 || *end != '\0' || end == argv[2] || port == 0 || port > UINT16_MAX) {
        fprintf(stderr, "TB_ARGUMENT invalid TCP port\n");
        return EXIT_FAILURE;
    }
    struct in_addr address;
    if (inet_pton(AF_INET, argv[1], &address) != 1) {
        fprintf(stderr, "TB_ARGUMENT invalid host IPv4 address\n");
        return EXIT_FAILURE;
    }
    struct stat existing;
    if (lstat("/dev/gpio", &existing) == 0) {
        fprintf(stderr, "TB_GPIO_BUSY /dev/gpio already exists; stop its owner before starting twinbenchd\n");
        return EXIT_FAILURE;
    }
    if (errno != ENOENT) {
        perror("TB_GPIO_CHECK");
        return EXIT_FAILURE;
    }
    tb_server_t *server = calloc(1, sizeof(*server));
    if (server == NULL || tb_server_init(server) != EOK) {
        fprintf(stderr, "TB_INIT server initialization failed\n");
        return EXIT_FAILURE;
    }
    for (int i = 3; i < argc; i += 2) {
        if (i + 1 >= argc || strcmp(argv[i], "--hcsr04") != 0 ||
            server->sensor_count == TB_HCSR04_MAX_SENSORS) {
            fprintf(stderr, "TB_ARGUMENT expected --hcsr04 TRIGGER:ECHO (at most %u sensors)\n",
                    (unsigned)TB_HCSR04_MAX_SENSORS);
            return EXIT_FAILURE;
        }
        const char *binding = argv[i + 1];
        char *tail = NULL;
        errno = 0;
        unsigned long trigger = strtoul(binding, &tail, 10);
        if (binding[0] < '0' || binding[0] > '9' || errno != 0 || *tail != ':' ||
            trigger >= TB_GPIO_COUNT) {
            fprintf(stderr, "TB_ARGUMENT invalid HC-SR04 trigger pin\n");
            return EXIT_FAILURE;
        }
        binding = tail + 1;
        unsigned long echo = strtoul(binding, &tail, 10);
        if (binding[0] < '0' || binding[0] > '9' || errno != 0 || *tail != '\0' ||
            echo >= TB_GPIO_COUNT ||
            tb_hcsr04_configure(server->core, (uint8_t)trigger, (uint8_t)echo) != TB_OK) {
            fprintf(stderr, "TB_ARGUMENT invalid or overlapping HC-SR04 binding\n");
            return EXIT_FAILURE;
        }
        ++server->sensor_count;
    }
    if (server->sensor_count != 0) {
        struct sched_param service = {.sched_priority = TB_SERVICE_PRIORITY};
        int error = pthread_setschedparam(pthread_self(), SCHED_RR, &service);
        if (error != EOK) {
            fprintf(stderr, "TB_SERVICE_SCHED error=%d\n", error);
            return EXIT_FAILURE;
        }
    }
    server->host = argv[1];
    server->port = (uint16_t)port;
    server->i2c_attach = name_attach(NULL, TB_I2C_SERVICE, 0);
    if (server->i2c_attach == NULL) {
        perror("TB_I2C_NAME_ATTACH");
        return EXIT_FAILURE;
    }
    dispatch_t *dispatch = dispatch_create();
    if (dispatch == NULL) {
        perror("TB_DISPATCH_CREATE");
        return EXIT_FAILURE;
    }
    resmgr_connect_funcs_t connect_funcs;
    resmgr_io_funcs_t io_funcs;
    /* Standard iofunc handlers (stat, chmod, chown, lseek, etc.) validate their own messages. */
    iofunc_func_init(_RESMGR_CONNECT_NFUNCS, &connect_funcs, _RESMGR_IO_NFUNCS, &io_funcs);
    connect_funcs.open = tb_io_open;
    io_funcs.msg = tb_io_msg;
    io_funcs.read = tb_io_read;
    io_funcs.unblock = tb_io_unblock;
    iofunc_funcs_t ocb_funcs = {.nfuncs = _IOFUNC_NFUNCS, .ocb_calloc = tb_ocb_alloc,
                               .ocb_free = tb_ocb_free};
    iofunc_mount_t mount = {0};
    mount.funcs = &ocb_funcs;
    resmgr_attr_t resmgr_attr = {0};
    resmgr_attr.nparts_max = 1;
    resmgr_attr.msg_max_size = 4096;
    tb_node_t nodes[TB_GPIO_COUNT + 2u];
    for (size_t i = 0; i < TB_GPIO_COUNT + 2u; ++i) {
        char path[32];
        mode_t mode = S_IFCHR | 0666;
        int flags = 0;
        nodes[i].server = server;
        nodes[i].node = (int)i - 1;
        if (i == 0) {
            (void)snprintf(path, sizeof(path), "/dev/gpio");
            mode = S_IFDIR | 0555;
            flags = _RESMGR_FLAG_DIR;
        } else if (i == TB_GPIO_COUNT + 1u) {
            (void)snprintf(path, sizeof(path), "/dev/gpio/msg");
        } else {
            (void)snprintf(path, sizeof(path), "/dev/gpio/%zu", i - 1u);
        }
        iofunc_attr_init(&nodes[i].attr, mode, NULL, NULL);
        nodes[i].attr.mount = &mount;
        if (resmgr_attach(dispatch, &resmgr_attr, path, _FTYPE_ANY, (unsigned)flags,
                          &connect_funcs, &io_funcs, &nodes[i].attr) == -1) {
            perror("TB_RESMGR_ATTACH");
            return EXIT_FAILURE;
        }
    }
    pthread_attr_t thread_attr;
    pthread_t link_thread;
    pthread_t i2c_thread;
    int error = pthread_attr_init(&thread_attr);
    if (error == EOK) {
        error = pthread_attr_setstacksize(&thread_attr, 256u * 1024u);
    }
    if (error == EOK) {
        error = pthread_create(&link_thread, &thread_attr, tb_link_thread, server);
    }
    if (error == EOK) {
        error = pthread_create(&i2c_thread, &thread_attr, tb_i2c_thread, server);
    }
    if (error != EOK) {
        fprintf(stderr, "TB_LINK_THREAD error=%d\n", error);
        return EXIT_FAILURE;
    }
    (void)pthread_attr_destroy(&thread_attr);
    if (server->sensor_count != 0) {
        pthread_t timing_thread;
        pthread_attr_t timing_attr;
        struct sched_param schedule = {.sched_priority = TB_TIMING_PRIORITY};
        error = pthread_attr_init(&timing_attr);
        if (error == EOK) error = pthread_attr_setstacksize(&timing_attr, 256u * 1024u);
        if (error == EOK) error = pthread_attr_setinheritsched(&timing_attr, PTHREAD_EXPLICIT_SCHED);
        if (error == EOK) error = pthread_attr_setschedpolicy(&timing_attr, SCHED_RR);
        if (error == EOK) error = pthread_attr_setschedparam(&timing_attr, &schedule);
        int inheritance = 0;
        if (error == EOK) error = pthread_attr_getinheritsched(&timing_attr, &inheritance);
        if (error == EOK && inheritance != PTHREAD_EXPLICIT_SCHED) error = EINVAL;
        if (error == EOK) error = pthread_create(&timing_thread, &timing_attr, tb_timing_thread, server);
        if (error != EOK) {
            fprintf(stderr, "TB_TIMING_CREATE error=%d\n", error);
            return EXIT_FAILURE;
        }
        (void)pthread_attr_destroy(&timing_attr);
        int policy;
        error = pthread_getschedparam(timing_thread, &policy, &schedule);
        if (error != EOK || policy != SCHED_RR || schedule.sched_priority != TB_TIMING_PRIORITY) {
            fprintf(stderr, "TB_TIMING_SCHED unexpected policy/priority error=%d\n", error);
            return EXIT_FAILURE;
        }
        fprintf(stderr, "TB_HCSR04_TIMING policy=SCHED_RR priority=%d sensors=%zu service_priority=%d "
                "cpus=%u active_wait=%s rise_delay_ns=%llu actual_priority=%d creation=explicit\n",
                TB_TIMING_PRIORITY, server->sensor_count, TB_SERVICE_PRIORITY,
                server->cpu_count, server->cpu_count > 1u ? "enabled" : "disabled-single-CPU-unmeasured",
                (unsigned long long)TB_HCSR04_RISE_DELAY_NS, schedule.sched_priority);
    }
    fprintf(stderr, "TB_READY /dev/gpio nodes=0..27,msg host=%s port=%u\n", server->host, server->port);
    dispatch_context_t *context = dispatch_context_alloc(dispatch);
    if (context == NULL) {
        perror("TB_DISPATCH_CONTEXT");
        return EXIT_FAILURE;
    }
    for (;;) {
        dispatch_context_t *ready = dispatch_block(context);
        if (ready == NULL) {
            if (errno == EINTR) {
                continue;
            }
            perror("TB_DISPATCH_BLOCK");
            return EXIT_FAILURE;
        }
        context = ready;
        (void)dispatch_handler(context);
    }
}
