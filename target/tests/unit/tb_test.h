/*
 * Minimal test helpers for TwinBench C unit tests (no third-party framework).
 * Each test file is one executable: call checks, then `return tb_test_result();` from main.
 */
#ifndef TB_TEST_H
#define TB_TEST_H

#include <stdio.h>

static int tb_test_failures = 0;

#define TB_CHECK(cond)                                                                  \
    do {                                                                                \
        if (!(cond)) {                                                                  \
            fprintf(stderr, "%s:%d: check failed: %s\n", __FILE__, __LINE__, #cond);    \
            tb_test_failures++;                                                         \
        }                                                                               \
    } while (0)

#define TB_CHECK_EQ_U(actual, expected)                                                 \
    do {                                                                                \
        unsigned long long tb_a_ = (unsigned long long)(actual);                        \
        unsigned long long tb_e_ = (unsigned long long)(expected);                      \
        if (tb_a_ != tb_e_) {                                                           \
            fprintf(stderr, "%s:%d: %s == %llu, expected %llu\n", __FILE__, __LINE__,   \
                    #actual, tb_a_, tb_e_);                                             \
            tb_test_failures++;                                                         \
        }                                                                               \
    } while (0)

static inline int tb_test_result(void) {
    return tb_test_failures == 0 ? 0 : 1;
}

#endif /* TB_TEST_H */
