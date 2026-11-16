#include "tb_core.h"
#include "tb_test.h"

int main(void) {
    TB_CHECK_EQ_U(tb_core_version(), (TB_CORE_VERSION_MAJOR << 16) | TB_CORE_VERSION_MINOR);
    return tb_test_result();
}
