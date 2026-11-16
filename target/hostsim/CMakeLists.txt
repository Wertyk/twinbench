add_library(tb_hostsim STATIC queues.c commands.c)
target_link_libraries(tb_hostsim PUBLIC tb_core)
target_include_directories(tb_hostsim PUBLIC ${CMAKE_CURRENT_SOURCE_DIR})
target_compile_definitions(tb_hostsim PUBLIC _POSIX_C_SOURCE=200809L)
target_compile_options(tb_hostsim PRIVATE ${TB_WARNINGS})

add_executable(twinbench-hostsim main.c)
target_link_libraries(twinbench-hostsim PRIVATE tb_hostsim)
target_compile_options(twinbench-hostsim PRIVATE ${TB_WARNINGS})
