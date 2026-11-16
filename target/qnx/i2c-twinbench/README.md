# Virtual I2C master for QNX 8

Build with `tools/qnx-build.sh`. Start `twinbenchd HOST_IPV4 PORT`, then
`i2c-twinbench --u1`. The QNX `libi2c-master` library supplies `main`, the
resource manager, message validation and bus serialization. Our callback table
supplies the virtual controller; no hardware privileges or mapped registers are
needed. The driver supports bus 1, 7-bit addresses and up to 512 bytes per phase.

Each transfer opens the `twinbench-i2c` service with `name_open`, sends a bounded
native message and closes the connection. `twinbenchd` owns both the LINK session
and the pure I2C core. Its separate native receive thread handles connect,
disconnect and unblock messages while its existing link thread completes RPCs.
Both threads have 256 KiB stacks; all core access and waiter ownership use the
same priority-inheritance mutex as GPIO. A nonblocking pipe wakes the link thread
after enqueue or TX overflow, outside the core mutex. Replies and diagnostics
also run after unlock; the bounded batch owns each claimed rcvid. The poll
deadline includes the earliest I2C deadline.

The core deadline is target `CLOCK_MONOTONIC` plus 2 seconds, with checked
addition. The driver's send/reply timeout is 3 seconds. These budgets allow for
QEMU TCG scheduling; they do not describe physical bus timing. Host NAK, timeout,
missing service and disconnected link produce a bus NAK. Session reset releases
every pending client and logs `TB_I2C_ABANDONED ... INCONCLUSIVE`; a reset is not
evidence of a simulated device timeout.

The send/reply timeout applies to the explicit RPC, not the internal messages in
`name_open`. A fatal native receive error terminates `twinbenchd` with an
`INCONCLUSIVE` diagnostic. On QNX 8.0.5, exit is observed to remove the channel:
the REPLY-blocked client gets ESRCH and a later `name_open` fails with ENOENT.
Local `name_open` is not observed to deliver `_IO_CONNECT` to this receiver.
The on-target runner injects a native receive failure during a driver transfer
and requires a bus NAK within 3 seconds, then repeats with the service unavailable.

Killing a REPLY-blocked client cancels its pending request without a timeout
NOTICE. Reviewer instrumentation identifies the unblock pulse as this run's
mechanism; disconnect cancellation is a defense-in-depth fallback, not tested
in isolation. The TLS detector covers test-daemon begin/reply errors,
connect/disconnect and link HELLO; it does not exercise the unblock path.
`MsgDeliverEvent` deliberately stays under the core mutex as a nonblocking
kernel call. The overflow runner checks session closure, reconnect, HELLO and
seq; it does not isolate the overflow wakeup from a previous enqueue's wake byte.

With `I2C_CAPS_FORCE_STOP` advertised, the installed framework is observed to use
one combined `xfer` for `DCMD_I2C_SENDRECV`. We implement that callback as one LINK request
with both phases and a final STOP. This preserves repeated START within the
combined transaction, without exposing an intermediate write to another client.
The on-target runner verifies a single combined frame, both small and 512-byte
phases, against the actual framework. Oversized phases and 10-bit addresses fail
before sending a LINK request.

Run `uv run python -m target.tests.ontarget.run_i2c_checks --port PORT --report
/tmp/i2c-report.txt` with the guest already running. The runner uses a test peer,
not sensor models. `--vm-status-file FILE` accepts captured VM status. Only its
own PIDs and exact deployed file names are removed; it never stops the VM.

Framework references: [driver interface](https://www.qnx.com/developers/docs/qnxeverywhere/com.qnx.doc.ddk/topic/i2c/driver_I2C_implementation.html),
[DDK example](https://www.qnx.com/developers/docs/qnxeverywhere/com.qnx.doc.ddk/topic/i2c/I2C_example.html).
The implementation is original; QNX example source is not included.
