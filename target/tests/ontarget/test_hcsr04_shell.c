/* Linker controls for the real GPIO receiver; never linked into the product. */
#include "tb_core.h"

#include <pthread.h>
#include <stdbool.h>
#include <stdio.h>
#include <sys/neutrino.h>
#include <unistd.h>

tb_status_t __real_tb_gpio_execute(tb_core_t *, const tb_gpio_command_t *, tb_gpio_result_t *);
tb_status_t __wrap_tb_gpio_execute(tb_core_t *, const tb_gpio_command_t *, tb_gpio_result_t *);
int __real_MsgReply(rcvid_t, long, const void *, size_t);
int __wrap_MsgReply(rcvid_t, long, const void *, size_t);
int __real_pthread_cond_signal(pthread_cond_t *);
int __wrap_pthread_cond_signal(pthread_cond_t *);
ssize_t __real_write(int, const void *, size_t);
ssize_t __wrap_write(int, const void *, size_t);

static _Thread_local bool awaiting_reply;

static void wake(const char *operation) {
    if (awaiting_reply) fprintf(stderr, "TB_TEST_WAKE_BEFORE_REPLY op=%s\n", operation);
}

tb_status_t __wrap_tb_gpio_execute(tb_core_t *core, const tb_gpio_command_t *command,
                                  tb_gpio_result_t *result) {
    tb_status_t status = __real_tb_gpio_execute(core, command, result);
    if (status == TB_OK && command->kind == TB_GPIO_WRITE && command->argument.level == 0)
        awaiting_reply = true;
    return status;
}

int __wrap_MsgReply(rcvid_t rcvid, long status, const void *data, size_t size) {
    int result = __real_MsgReply(rcvid, status, data, size);
    if (awaiting_reply) {
        awaiting_reply = false;
        fprintf(stderr, "TB_TEST_REPLY_ORDER_OK\n");
    }
    return result;
}

int __wrap_pthread_cond_signal(pthread_cond_t *condition) {
    wake("timing");
    return __real_pthread_cond_signal(condition);
}

ssize_t __wrap_write(int fd, const void *data, size_t size) {
    wake("TX");
    return __real_write(fd, data, size);
}
