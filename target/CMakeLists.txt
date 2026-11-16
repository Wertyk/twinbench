cmake_minimum_required(VERSION 3.28)
project(twinbench VERSION 0.1.0 LANGUAGES C)

set(CMAKE_C_STANDARD 17)
set(CMAKE_C_STANDARD_REQUIRED ON)
set(CMAKE_C_EXTENSIONS OFF)

option(TB_SANITIZE "Build host targets with AddressSanitizer and UndefinedBehaviorSanitizer" OFF)

# Shared warning set for every TwinBench target.
set(TB_WARNINGS -Wall -Wextra -Wpedantic -Wconversion -Wshadow -Werror)

option(TB_FUZZ "Build libFuzzer robustness harnesses for tb_core instead of the host twin and unit tests" OFF)

if(TB_FUZZ)
  # Coverage feedback and sanitizers must instrument tb_core itself, not only the harnesses.
  add_compile_options(-fsanitize=fuzzer-no-link,address,undefined -fno-omit-frame-pointer -fno-sanitize-recover=all)
  add_link_options(-fsanitize=address,undefined)
endif()

if(TB_SANITIZE)
  add_compile_options(-fsanitize=address,undefined -fno-omit-frame-pointer -fno-sanitize-recover=all)
  add_link_options(-fsanitize=address,undefined)
endif()

# Pure core: never includes a QNX header, so it must also build on the macOS host.
add_subdirectory(core)

if(CMAKE_SYSTEM_NAME STREQUAL "QNX")
  add_subdirectory(qnx/twinbenchd)
  add_subdirectory(qnx/i2c-twinbench)
elseif(TB_FUZZ)
  add_subdirectory(tests/fuzz)
else()
  add_subdirectory(hostsim)
  enable_testing()
  add_subdirectory(tests/unit)
endif()
