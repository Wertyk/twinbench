add_executable(i2c-twinbench driver.c)
target_compile_definitions(i2c-twinbench PRIVATE _QNX_SOURCE)
target_compile_options(i2c-twinbench PRIVATE ${TB_WARNINGS})
target_link_libraries(i2c-twinbench PRIVATE i2c-master secpol)

add_executable(test_i2c ../../tests/ontarget/test_i2c.c)
target_compile_definitions(test_i2c PRIVATE _QNX_SOURCE)
target_compile_options(test_i2c PRIVATE ${TB_WARNINGS})
