# libFuzzer robustness harnesses for the pure core. Built only by the `fuzz` preset (TB_FUZZ=ON).
include(CheckCSourceCompiles)

set(CMAKE_REQUIRED_FLAGS "-fsanitize=fuzzer")
check_c_source_compiles("
#include <stddef.h>
#include <stdint.h>
int LLVMFuzzerTestOneInput(const uint8_t *data, size_t size) { (void)data; (void)size; return 0; }
" TB_HAVE_LIBFUZZER)
unset(CMAKE_REQUIRED_FLAGS)
if(NOT TB_HAVE_LIBFUZZER)
  message(FATAL_ERROR
    "The fuzz preset needs a clang that ships libFuzzer; Apple clang does not. "
    "Configure in a fresh build directory with CC set, for example "
    "CC=\"$(brew --prefix llvm)/bin/clang\" on macOS or CC=clang on Linux.")
endif()

function(tb_fuzz_target name)
  add_executable(${name} ${name}.c)
  target_link_libraries(${name} PRIVATE tb_core)
  target_compile_options(${name} PRIVATE ${TB_WARNINGS})
  target_link_options(${name} PRIVATE -fsanitize=fuzzer)
endfunction()

tb_fuzz_target(fuzz_link)
tb_fuzz_target(fuzz_client)
