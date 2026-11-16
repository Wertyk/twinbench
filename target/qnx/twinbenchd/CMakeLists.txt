set(TB_GPIO_INCLUDE "${PROJECT_SOURCE_DIR}/../third_party/qnx/rpi-hw-samples/common/system/gpio")
if(NOT EXISTS "${TB_GPIO_INCLUDE}/sys/rpi_gpio.h")
  message(FATAL_ERROR "Run scripts/fetch-qnx-deps.sh before building twinbenchd")
endif()

add_executable(twinbenchd main.c server.c rpi_gpio_wire.c link.c i2c.c timing.c)
set_source_files_properties(rpi_gpio_wire.c PROPERTIES INCLUDE_DIRECTORIES "${TB_GPIO_INCLUDE}")
target_compile_definitions(twinbenchd PRIVATE _QNX_SOURCE)
target_compile_options(twinbenchd PRIVATE ${TB_WARNINGS})
target_link_libraries(twinbenchd PRIVATE tb_core socket)

add_executable(test_i2c_begin_errors main.c server.c rpi_gpio_wire.c link.c i2c.c timing.c
  ../../tests/ontarget/test_i2c_begin_errors.c)
target_compile_definitions(test_i2c_begin_errors PRIVATE _QNX_SOURCE)
target_compile_options(test_i2c_begin_errors PRIVATE ${TB_WARNINGS})
target_link_options(test_i2c_begin_errors PRIVATE -Wl,--wrap=tb_i2c_begin -Wl,--wrap=MsgReceive
  -Wl,--wrap=tb_unlock_core -Wl,--wrap=pthread_mutex_lock -Wl,--wrap=pthread_mutex_unlock
  -Wl,--wrap=write -Wl,--wrap=fprintf -Wl,--wrap=MsgReply -Wl,--wrap=MsgError)
target_link_libraries(test_i2c_begin_errors PRIVATE tb_core socket)

add_executable(test_gpio_wire ../../tests/ontarget/test_gpio_wire.c)
target_include_directories(test_gpio_wire PRIVATE "${TB_GPIO_INCLUDE}")
target_compile_definitions(test_gpio_wire PRIVATE _QNX_SOURCE)
target_compile_options(test_gpio_wire PRIVATE ${TB_WARNINGS})

add_executable(test_tx_overflow ../../tests/ontarget/test_tx_overflow.c)
target_include_directories(test_tx_overflow PRIVATE "${TB_GPIO_INCLUDE}")
target_compile_definitions(test_tx_overflow PRIVATE _QNX_SOURCE)
target_compile_options(test_tx_overflow PRIVATE ${TB_WARNINGS})

add_executable(test_frame_timeout ../../tests/ontarget/test_frame_timeout.c)
target_include_directories(test_frame_timeout PRIVATE "${TB_GPIO_INCLUDE}")
target_compile_definitions(test_frame_timeout PRIVATE _QNX_SOURCE)
target_compile_options(test_frame_timeout PRIVATE ${TB_WARNINGS})

add_executable(test_fault ../../tests/ontarget/test_fault.c)
target_include_directories(test_fault PRIVATE "${TB_GPIO_INCLUDE}")
target_compile_definitions(test_fault PRIVATE _QNX_SOURCE)
target_compile_options(test_fault PRIVATE ${TB_WARNINGS})

add_executable(test_timing_wait ../../tests/ontarget/test_timing_wait.c)
target_link_libraries(test_timing_wait PRIVATE tb_core)
target_compile_definitions(test_timing_wait PRIVATE _QNX_SOURCE)
target_compile_options(test_timing_wait PRIVATE ${TB_WARNINGS})

add_executable(test_hcsr04_shell main.c server.c rpi_gpio_wire.c link.c i2c.c timing.c
  ../../tests/ontarget/test_hcsr04_shell.c)
target_compile_definitions(test_hcsr04_shell PRIVATE _QNX_SOURCE)
target_compile_options(test_hcsr04_shell PRIVATE ${TB_WARNINGS})
target_link_options(test_hcsr04_shell PRIVATE -Wl,--wrap=tb_gpio_execute -Wl,--wrap=MsgReply
  -Wl,--wrap=pthread_cond_signal -Wl,--wrap=write)
target_link_libraries(test_hcsr04_shell PRIVATE tb_core socket)

add_executable(test_hcsr04_wait timing.c ../../tests/ontarget/test_hcsr04_wait.c)
target_compile_definitions(test_hcsr04_wait PRIVATE _QNX_SOURCE)
target_compile_options(test_hcsr04_wait PRIVATE ${TB_WARNINGS})
target_link_options(test_hcsr04_wait PRIVATE -Wl,--wrap=pthread_mutex_lock -Wl,--wrap=pthread_mutex_unlock
  -Wl,--wrap=pthread_cond_wait -Wl,--wrap=pthread_cond_timedwait)
target_link_libraries(test_hcsr04_wait PRIVATE tb_core)
