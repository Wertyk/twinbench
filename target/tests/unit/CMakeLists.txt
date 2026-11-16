# One executable per test file; every test is registered with CTest.
function(tb_unit_test name)
  add_executable(${name} ${name}.c)
  target_link_libraries(${name} PRIVATE tb_core)
  target_compile_options(${name} PRIVATE ${TB_WARNINGS})
  add_test(NAME ${name} COMMAND ${name})
endfunction()

tb_unit_test(test_version)
tb_unit_test(test_core_gpio)
tb_unit_test(test_core_events)
tb_unit_test(test_core_pwm)
tb_unit_test(test_core_session)
tb_unit_test(test_core_i2c)
add_executable(test_core_hcsr04 test_core_hcsr04.c)
target_link_libraries(test_core_hcsr04 PRIVATE tb_core)
target_compile_options(test_core_hcsr04 PRIVATE ${TB_WARNINGS})
foreach(scenario negotiation configuration min 343mm 1000mm max missing zero below above u32max
                 repeat_before repeat_during short late fault_low fault_high fault_disconnect
                 retained_low retained_high retained_disconnect trigger_fault reset_before reset_during
                 phys_time phys_queue phys_future phys_equal multiple overflow ports)
  add_test(NAME test_core_hcsr04_${scenario} COMMAND test_core_hcsr04 ${scenario})
endforeach()
add_executable(test_core_fault test_core_fault.c)
target_link_libraries(test_core_fault PRIVATE tb_core)
target_compile_options(test_core_fault PRIVATE ${TB_WARNINGS})
foreach(scenario negotiation receipt_order stuck_reads stuck_edges stuck_latch stuck_input
                 disconnect_input disconnect_output gpio_replacement clear_no_fault gpio_isolation
                 pull_notice write_observations i2c_fault_bits
                 pwm nak_local nak_pending nak_slot nak_wrap nak_validation i2c_isolation disconnect_pending
                 disconnect_completed late_response i2c_replacement session_reset port_failure)
  add_test(NAME test_core_fault_${scenario} COMMAND test_core_fault ${scenario})
endforeach()
foreach(kind disconnect stuck_low stuck_high)
  foreach(scenario pending_release pending_last pending_notice pending_replace pending_reset pending_direct)
    add_test(NAME test_core_fault_${scenario}_${kind} COMMAND test_core_fault ${scenario} ${kind})
  endforeach()
endforeach()
tb_unit_test(test_link_codec)
target_compile_definitions(test_link_codec PRIVATE
  TB_LINK_VECTORS="${CMAKE_CURRENT_SOURCE_DIR}/../../../protocol/vectors/link-v1.txt"
)

foreach(name test_hostsim_queues test_hostsim_process test_hostsim_runtime)
  add_executable(${name} ${name}.c)
  target_link_libraries(${name} PRIVATE tb_hostsim)
  target_compile_options(${name} PRIVATE ${TB_WARNINGS})
endforeach()
add_test(NAME test_hostsim_queues COMMAND test_hostsim_queues)
add_test(NAME test_hostsim_overflow_inputs COMMAND test_hostsim_runtime)
add_test(NAME test_hostsim_tx_overflow_quit COMMAND test_hostsim_runtime quit)
foreach(scenario led_button reconnect deferred recoverable version framing commands
                 fault_stuck fault_nak fault_disconnect fault_deferred
                 i2c i2c_disconnect i2c_reconnect i2c_quit i2c_read_len stdin_null
                 i2c_cancel i2c_cancel_unknown i2c_cancel_late i2c_cancel_slot_free
                 timeout prehello sigint sigterm disconnect reconnect_timeout output_closed
                 late_inputs late_sync flags_nonblock connect_retry setup_error
                 tx_overflow tx_overflow_reconnect
                 frame_timeout frame_timeout_reconnect frame_payload_timeout frame_prehello_timeout frame_idle)
  add_test(NAME test_hostsim_${scenario}
    COMMAND test_hostsim_process $<TARGET_FILE:twinbench-hostsim> ${scenario})
  set_tests_properties(test_hostsim_${scenario} PROPERTIES TIMEOUT 15)
endforeach()
add_test(NAME test_hostsim_i2c_tx_overflow
  COMMAND test_hostsim_process $<TARGET_FILE:test_hostsim_runtime> i2c_tx_overflow)
set_tests_properties(test_hostsim_i2c_tx_overflow PROPERTIES TIMEOUT 15)

add_executable(test_hostsim_hcsr04 test_hostsim_hcsr04.c)
target_link_libraries(test_hostsim_hcsr04 PRIVATE tb_hostsim)
target_compile_options(test_hostsim_hcsr04 PRIVATE ${TB_WARNINGS})
foreach(scenario series missing fault reset unconfigured no_option unnegotiated unknown_kind
                 invalid_13:13 invalid_28:25 invalid_13:28 invalid_13: invalid_:25 invalid_-1:25
                 invalid_13:25x invalid_13:25:2)
  add_test(NAME test_hostsim_hcsr04_${scenario}
    COMMAND test_hostsim_hcsr04 $<TARGET_FILE:twinbench-hostsim> ${scenario})
  set_tests_properties(test_hostsim_hcsr04_${scenario} PROPERTIES TIMEOUT 15)
endforeach()
