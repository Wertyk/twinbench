#include "hostsim.h"
#include <errno.h>
#include <stdlib.h>
#include <string.h>

static bool decimal(const char *word, uint64_t maximum, uint64_t *value) {
    if (word[0] < '0' || word[0] > '9') return false;
    errno = 0;
    char *end = NULL;
    unsigned long long number = strtoull(word, &end, 10);
    if (errno != 0 || *end != '\0' || number > maximum) return false;
    *value = (uint64_t)number;
    return true;
}

static int hex_digit(char digit) {
    if (digit >= '0' && digit <= '9') return digit - '0';
    if (digit >= 'a' && digit <= 'f') return digit - 'a' + 10;
    if (digit >= 'A' && digit <= 'F') return digit - 'A' + 10;
    return -1;
}

static tb_status_t i2c_command(tb_core_t *core, const char *name, char *save,
                              uint64_t now, uint64_t *value) {
    if (strcmp(name, "I2C_CANCEL") == 0) {
        char *word = strtok_r(NULL, " \t\r", &save);
        uint64_t seq = 0;
        if (word == NULL || !decimal(word, UINT32_MAX, &seq) ||
            strtok_r(NULL, " \t\r", &save) != NULL) return TB_EINVAL;
        tb_status_t status = tb_i2c_cancel(core, (uint32_t)seq);
        if (status == TB_OK) *value = seq;
        return status;
    }
    bool send = strcmp(name, "I2C_SEND") == 0;
    bool recv = strcmp(name, "I2C_RECV") == 0;
    bool combined = strcmp(name, "I2C_SENDRECV") == 0;
    if (!send && !recv && !combined) return TB_EINVAL;
    char *words[6];
    size_t count = 0;
    for (char *word = strtok_r(NULL, " \t\r", &save); word != NULL;
         word = strtok_r(NULL, " \t\r", &save)) {
        if (count == 6u) return TB_EINVAL;
        words[count++] = word;
    }
    if (count != (combined ? 6u : 5u)) return TB_EINVAL;
    uint64_t args[5] = {0};
    const uint64_t limits[] = {UINT8_MAX, UINT8_MAX, UINT8_MAX, UINT64_MAX, UINT16_MAX};
    for (size_t i = 0; i < (send ? 4u : 5u); ++i)
        if (!decimal(words[i], limits[i], &args[i])) return TB_EINVAL;
    if (args[3] == 0u || args[3] > UINT64_MAX - now) return TB_EINVAL;
    tb_i2c_request_t request = {.bus = (uint8_t)args[0], .address = (uint8_t)args[1],
                               .stop = (uint8_t)args[2], .read_len = (uint16_t)args[4]};
    if (!recv) {
        const char *hex = words[combined ? 5 : 4];
        size_t length = strlen(hex);
        if (length == 0u || length > TB_I2C_MAX_DATA * 2u || length % 2u != 0u) return TB_EINVAL;
        request.write_len = (uint16_t)(length / 2u);
        for (size_t i = 0; i < request.write_len; ++i) {
            int high = hex_digit(hex[2u * i]), low = hex_digit(hex[2u * i + 1u]);
            if (high < 0 || low < 0) return TB_EINVAL;
            request.data[i] = (uint8_t)(16 * high + low);
        }
    }
    uint32_t seq = 0;
    tb_status_t status = tb_i2c_begin(core, &request, now + args[3], &seq);
    if (status == TB_OK) *value = seq;
    return status;
}

tb_status_t tb_hostsim_command(tb_core_t *core, char *line, uint64_t now,
                              uint64_t *value, bool *quit) {
    char *save = NULL;
    char *name = strtok_r(line, " \t\r", &save);
    uint64_t args[5] = {0};
    size_t count = 0;
    *value = 0;
    *quit = false;
    if (name == NULL) return TB_EINVAL;
    if (strncmp(name, "I2C_", 4) == 0) return i2c_command(core, name, save, now, value);
    for (char *word = strtok_r(NULL, " \t\r", &save); word != NULL;
         word = strtok_r(NULL, " \t\r", &save)) {
        if (count == 5u || !decimal(word, UINT64_MAX, &args[count])) return TB_EINVAL;
        ++count;
    }
    if (count == 0u) {
        if (strcmp(name, "NOW") == 0) { *value = now; return TB_OK; }
        if (strcmp(name, "DROPPED") == 0) { *value = tb_link_dropped(core); return TB_OK; }
        if (strcmp(name, "QUIT") == 0) { *quit = true; return TB_OK; }
    }
    if (strcmp(name, "REMOVE_OWNER") == 0 && count == 1u && args[0] <= UINT32_MAX) {
        tb_event_remove_owner(core, (uint32_t)args[0]);
        return TB_OK;
    }
    if (count == 0u || args[0] > UINT8_MAX) return TB_EINVAL;
    if (strcmp(name, "REMOVE") == 0 && count == 2u && args[1] <= UINT32_MAX)
        return tb_event_remove(core, (uint8_t)args[0], (uint32_t)args[1]);
    tb_gpio_command_t command = {.pin = (uint8_t)args[0]};
    if (strcmp(name, "EVENT") == 0 && count == 4u && args[1] <= UINT32_MAX &&
        args[3] <= UINT8_MAX) {
        command.kind = TB_GPIO_ADD_EVENT;
        command.argument.event = (tb_event_registration_t){(uint32_t)args[1], args[2],
                                                           (uint8_t)args[3]};
    } else if (strcmp(name, "PWM_SETUP") == 0 && count == 4u && args[1] <= UINT16_MAX &&
               args[2] <= UINT32_MAX && args[3] <= UINT8_MAX) {
        command.kind = TB_GPIO_PWM_SETUP;
        command.argument.pwm_setup.range = (uint16_t)args[1];
        command.argument.pwm_setup.frequency_hz = (uint32_t)args[2];
        command.argument.pwm_setup.mode = (uint8_t)args[3];
    } else if (strcmp(name, "PWM_DUTY") == 0 && count == 2u && args[1] <= UINT16_MAX) {
        command.kind = TB_GPIO_PWM_DUTY;
        command.argument.duty = (uint16_t)args[1];
    } else if (count == 1u && strcmp(name, "GET_SELECT") == 0) {
        command.kind = TB_GPIO_GET_SELECT;
    } else if (count == 1u && strcmp(name, "READ") == 0) {
        command.kind = TB_GPIO_READ;
    } else if (count == 2u && args[1] <= UINT8_MAX) {
        if (strcmp(name, "SELECT") == 0) command.kind = TB_GPIO_SET_SELECT;
        else if (strcmp(name, "WRITE") == 0) command.kind = TB_GPIO_WRITE;
        else if (strcmp(name, "PUD") == 0) command.kind = TB_GPIO_PUD;
        else return TB_EINVAL;
        command.argument.level = (uint8_t)args[1];
    } else return TB_EINVAL;
    tb_gpio_result_t result = {0};
    tb_status_t status = tb_gpio_execute(core, &command, &result);
    if (status == TB_OK) *value = result.value;
    return status;
}
