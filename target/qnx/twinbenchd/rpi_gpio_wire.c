#include "server.h"

#include <errno.h>
#include <string.h>
#include <sys/neutrino.h>
#include <sys/rpi_gpio.h>

static bool message_fits(const resmgr_context_t *ctp, size_t size) {
    return tb_message_has(ctp, size) && (size_t)ctp->info.srcmsglen - ctp->offset == size;
}

static int native_select(uint32_t select) {
    switch (select) {
        case TB_SELECT_INPUT: return RPI_GPIO_FUNC_IN;
        case TB_SELECT_OUTPUT: return RPI_GPIO_FUNC_OUT;
        case TB_SELECT_ALT0: return RPI_GPIO_FUNC_ALT_0;
        case TB_SELECT_ALT1: return RPI_GPIO_FUNC_ALT_1;
        case TB_SELECT_ALT2: return RPI_GPIO_FUNC_ALT_2;
        case TB_SELECT_ALT3: return RPI_GPIO_FUNC_ALT_3;
        case TB_SELECT_ALT4: return RPI_GPIO_FUNC_ALT_4;
        case TB_SELECT_ALT5: return RPI_GPIO_FUNC_ALT_5;
        default: return -1;
    }
}

static int core_select(unsigned value) {
    switch (value) {
        case RPI_GPIO_FUNC_IN: return TB_SELECT_INPUT;
        case RPI_GPIO_FUNC_OUT: return TB_SELECT_OUTPUT;
        case RPI_GPIO_FUNC_ALT_0: return TB_SELECT_ALT0;
        case RPI_GPIO_FUNC_ALT_1: return TB_SELECT_ALT1;
        case RPI_GPIO_FUNC_ALT_2: return TB_SELECT_ALT2;
        case RPI_GPIO_FUNC_ALT_3: return TB_SELECT_ALT3;
        case RPI_GPIO_FUNC_ALT_4: return TB_SELECT_ALT4;
        case RPI_GPIO_FUNC_ALT_5: return TB_SELECT_ALT5;
        default: return -1;
    }
}

static bool event_type_valid(const struct sigevent *event) {
    switch (SIGEV_GET_TYPE(event)) {
        case SIGEV_NONE: case SIGEV_SIGNAL: case SIGEV_SIGNAL_CODE: case SIGEV_SIGNAL_THREAD:
        case SIGEV_PULSE: case SIGEV_UNBLOCK: case SIGEV_INTR: case SIGEV_THREAD: return true;
        default: return false;
    }
}

static int add_event(resmgr_context_t *ctp, const void *msg, tb_ocb_t *ocb) {
    if (!message_fits(ctp, sizeof(rpi_gpio_event_t))) {
        return EINVAL;
    }
    rpi_gpio_event_t native;
    memcpy(&native, msg, sizeof(native));
    unsigned allowed = RPI_EVENT_EDGE_RISING | RPI_EVENT_EDGE_FALLING;
    if (native.gpio >= TB_GPIO_COUNT || native.detect == 0 || (native.detect & ~allowed) != 0) {
        return EINVAL;
    }
    int verification = MsgVerifyEvent(ctp->rcvid, &native.event);
    /* Event authorization alone does not reject unknown notification kinds. */
    if (verification != EOK || !event_type_valid(&native.event)) {
        return EINVAL;
    }
    uint8_t edges = 0;
    if ((native.detect & RPI_EVENT_EDGE_RISING) != 0) {
        edges |= TB_EDGE_RISING;
    }
    if ((native.detect & RPI_EVENT_EDGE_FALLING) != 0) {
        edges |= TB_EDGE_FALLING;
    }
    tb_event_registration_t registration = {ocb->owner, (uint64_t)native.gpio + 1u, edges};
    tb_server_t *server = ocb->server;
    pthread_mutex_lock(&server->mutex);
    tb_status_t status = tb_event_add(server->core, (uint8_t)native.gpio, &registration);
    if (status == TB_OK) {
        server->events[native.gpio] = (tb_native_event_t){
            .active = true, .owner = ocb->owner, .rcvid = ctp->rcvid, .event = native.event
        };
    }
    tb_unlock_core(server);
    return tb_native_errno(status);
}

static int pwm_setup(resmgr_context_t *ctp, const void *msg, tb_ocb_t *ocb) {
    if (!message_fits(ctp, sizeof(rpi_gpio_pwm_t))) {
        return EINVAL;
    }
    rpi_gpio_pwm_t native;
    memcpy(&native, msg, sizeof(native));
    if (native.gpio >= TB_GPIO_COUNT || native.range != TB_PWM_RANGE || native.frequency == 0 ||
        (native.mode != RPI_PWM_MODE_MS && native.mode != RPI_PWM_MODE_PWM)) {
        return EINVAL;
    }
    uint8_t mode = native.mode == RPI_PWM_MODE_MS ? TB_PWM_MODE_MS : TB_PWM_MODE_BALANCED;
    pthread_mutex_lock(&ocb->server->mutex);
    tb_status_t status = tb_pwm_setup(ocb->server->core, (uint8_t)native.gpio,
                                    (uint16_t)native.range, native.frequency, mode);
    tb_unlock_core(ocb->server);
    return tb_native_errno(status);
}

int tb_io_msg(resmgr_context_t *ctp, io_msg_t *msg, tb_ocb_t *ocb) {
    if (!tb_message_has(ctp, sizeof(struct _io_msg))) {
        return EINVAL;
    }
    if (msg->i.mgrid != RPI_GPIO_IOMGR || ocb->node != (int)TB_GPIO_COUNT) {
        return ENOSYS;
    }
    if (msg->i.subtype == RPI_GPIO_ADD_EVENT) {
        return add_event(ctp, msg, ocb);
    }
    if (msg->i.subtype == RPI_GPIO_PWM_SETUP) {
        return pwm_setup(ctp, msg, ocb);
    }
    switch (msg->i.subtype) {
        case RPI_GPIO_SET_SELECT: case RPI_GPIO_GET_SELECT: case RPI_GPIO_WRITE:
        case RPI_GPIO_READ: case RPI_GPIO_PUD: case RPI_GPIO_PWM_DUTY: break;
        default: return ENOSYS;
    }
    if (!message_fits(ctp, sizeof(rpi_gpio_msg_t))) {
        return EINVAL;
    }
    rpi_gpio_msg_t native;
    memcpy(&native, msg, sizeof(native));
    if (native.gpio >= TB_GPIO_COUNT) {
        return EINVAL;
    }
    tb_gpio_command_t command = {.pin = (uint8_t)native.gpio};
    switch (native.hdr.subtype) {
        case RPI_GPIO_SET_SELECT: {
            int select = core_select(native.value);
            if (select < 0) {
                return EINVAL;
            }
            command.kind = TB_GPIO_SET_SELECT;
            command.argument.select = (uint8_t)select;
            break;
        }
        case RPI_GPIO_GET_SELECT: command.kind = TB_GPIO_GET_SELECT; break;
        case RPI_GPIO_READ: command.kind = TB_GPIO_READ; break;
        case RPI_GPIO_WRITE:
            if (native.value > 1u) {
                return EINVAL;
            }
            command.kind = TB_GPIO_WRITE;
            command.argument.level = (uint8_t)native.value;
            break;
        case RPI_GPIO_PUD:
            command.kind = TB_GPIO_PUD;
            switch (native.value) {
                case RPI_GPIO_PUD_OFF: command.argument.pull = TB_PULL_OFF; break;
                case RPI_GPIO_PUD_DOWN: command.argument.pull = TB_PULL_DOWN; break;
                case RPI_GPIO_PUD_UP: command.argument.pull = TB_PULL_UP; break;
                default: return EINVAL;
            }
            break;
        case RPI_GPIO_PWM_DUTY:
            if (native.value > TB_PWM_RANGE) {
                return EINVAL;
            }
            command.kind = TB_GPIO_PWM_DUTY;
            command.argument.duty = (uint16_t)native.value;
            break;
        default: return ENOSYS;
    }
    tb_gpio_result_t result;
    pthread_mutex_lock(&ocb->server->mutex);
    tb_status_t status = tb_gpio_execute(ocb->server->core, &command, &result);
    if (status != TB_OK) {
        tb_unlock_core(ocb->server);
        return tb_native_errno(status);
    }
    if (command.kind == TB_GPIO_GET_SELECT || command.kind == TB_GPIO_SET_SELECT) {
        native.value = (unsigned)native_select(result.value);
    } else {
        native.value = result.value;
    }
    if (ocb->server->sensor_count != 0 && command.kind == TB_GPIO_WRITE && command.argument.level == 0) {
        return tb_unlock_core_reply(ocb->server, ctp, &native, sizeof(native));
    }
    tb_unlock_core(ocb->server);
    return tb_reply(ctp, EOK, &native, sizeof(native));
}
