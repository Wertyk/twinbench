#include "climate.h"

#include <stdlib.h>

int main(void)
{
    if (!climate_init()) {
        return EXIT_FAILURE;
    }
    bool heartbeat = false;
    bool alarm = false;
    int result = EXIT_SUCCESS;
    while (climate_running()) {
        const struct timespec start = climate_now();
        heartbeat = !heartbeat;
        if (!climate_outputs(heartbeat, alarm)) {
            result = EXIT_FAILURE;
            break;
        }
        const struct reading value = climate_read();
        climate_print(value);
        alarm = !value.valid;
        climate_wait_until(climate_after(start, HEARTBEAT_MS));
    }
    climate_close();
    return result;
}
