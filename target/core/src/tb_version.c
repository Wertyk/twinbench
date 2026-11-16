#include "tb_core.h"

uint32_t tb_core_version(void) {
    return (TB_CORE_VERSION_MAJOR << 16) | TB_CORE_VERSION_MINOR;
}
