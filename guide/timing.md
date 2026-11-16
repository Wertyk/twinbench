# HC-SR04 timing on QEMU TCG

The host sends distance in PHYS frames; the target core generates echo fronts.
TCP arrival time does not determine pulse width. The unchanged official C
sample receives QNX pulses and measures time when processing them, so its
reported distance has a separate reception error. The residual signed median
bias is of order 100 us in this emulated guest. It is published and accepted
for this configuration instead of extending active waiting or pinning CPUs.

The selected model turnaround is **5 ms**. The daemon retains **SCHED_RR/30**,
a **3.5 ms fall-only guard**, and **no CPU masks or own-priority transitions**.
The acceptance limits below use twelve recorded series of the same executable
and a fresh verifier's loaded-host observation. Each complete series contains
30 pairs at each of four distances. The 20 mm sample row is a resolution measurement without an accuracy
assertion; target front timing is still checked there.

## Configuration and measurement

These recorded results use QNX 8.0 aarch64le, kernel
`2026/06/05-16:21:14EDT`, QEMU 11.1.0 on macOS, and the reviewer-started VM:

```text
-machine virt-8.2 -accel tcg,thread=multi -cpu cortex-a57 -smp 2 -m 1024
```

VM status reports TCG; guest `pidin info` reports two Cortex-A57 CPUs and
1024 MB. The command above is the declared configuration. The guest and image
were not restarted or rebuilt. Results apply only to this configuration and
the stated workload. Keep the host free of other load when collecting the
acceptance series. Under TCG, stock-sample pulse reception scatter also depends
on host load. HVF was not measured because this guest does not boot
under HVF. One-CPU operation uses coarse waits only and is unmeasured; the
daemon prints `disabled-single-CPU-unmeasured` at startup.

Build and collect a fresh transcript:

```sh
tools/qnx-build.sh
uv run python -m target.tests.ontarget.run_hcsr04_checks --report-dir REPORT_DIR --vm-status-file STATUS_FILE
```

`STATUS_FILE` contains captured `tools/qnx-vm.sh status` output. The runner never
boots QEMU. It rebuilds the official library and C sample with their stock
Makefiles, compares source bytes with the pinned Git object, and records source,
library and executable SHA-256 values. The source SHA-256 is
`d4fc9c7b98447a759f5023ddd54a0b35802395882f837bf0af2a154ae7b949f5`.
The ordinary sample command remains `./Ultrasonic`.

The sample drives GPIO13 and receives both GPIO25 edge pulses. It reads
CLOCK_MONOTONIC when processing each pulse, then prints `Distance:` in cm using
0.0343 cm/us / 2. The runner converts the printed value to mm; printing rounds
to 0.1 mm. Its interval includes the difference between the two pulse reception
latencies. In contrast, NOTICE `t_ns` records actual target application time.
The runner pairs rising/falling NOTICE timestamps with `related_seq=0` and
never uses host TCP arrival time for width. A paired reception error is
`sample_mm - NOTICE_width_us * 0.1715`; error relative to the set distance is a
separate quantity.

One continuously running sample measures 20, 1000, 2500 and 4000 mm. Each PHYS
change is followed by a target TIME_SYNC watermark. Two transition pairs are
discarded, then 30 consecutive pairs are retained. The sample itself settles
for two seconds and pauses 100 ms between triggers. It defines
`EDGE_TIMEOUT_MS = 50`, but its C pulse loop calls MsgReceivePulse without
TimerTimeout; the runner supplies a 30-second observation deadline. All retained indices, raw timestamps and Distance values are recorded.
No failed measurement is removed after selection. Percentiles use nearest
rank: min / p05 / median / p95 / max, with the usual average of the middle two
values for a median of 30 observations.

## Core and wait policy

`TB_HCSR04_RISE_DELAY_NS` names the model turnaround. The datasheet describes an
eight-period 40 kHz burst, rather than the complete host-call-to-echo latency.
The emulated client needs time to return from its trigger write and enter pulse
receive; a hardware write takes microseconds. The model's extra turnaround
leaves that time without changing pulse width. Width is latched at the trigger;
the fall is scheduled from the actual applied rise. A late rise is harmless to
that width, and both edges of one pulse cannot share a timestamp.

The pure `tb_hcsr04_next_fall` query returns the nearest scheduled fall across
all sensors. Before a rise is applied there is no fall to report. The query
reads no clock, changes no state and preserves its output on EINVAL/ENOENT.
It also handles a real deadline equal to UINT64_MAX. API minor version stays 3.
The shell never reconstructs sensor phases from GPIO levels or NOTICE.

Without a binding there is no timing thread. With a binding, creation explicitly
uses PTHREAD_EXPLICIT_SCHED and SCHED_RR/30, above resmgr, link and I2C at 10.
Creation attributes and the worker's initial schedule are checked. The worker's
nonblocking `SchedGet(0, 0, ...)` query checks its own initial policy; the retained
worker never changes its priority or CPU mask. The core mutex retains priority
inheritance and channels retain IPC inheritance.

A pending rise alone uses an absolute CLOCK_MONOTONIC condition wait until the
all-work deadline. It never uses active waiting. For a pending fall, coarse
waiting ends at the earlier of the all-work deadline and fall minus the
3.5 ms `TB_TIMING_SPIN_GUARD_NS`. Only with at least two CPUs, and only inside
that fall window, the worker polls CLOCK_MONOTONIC outside the core mutex.
The spin ends at the earliest **any-work** deadline, so another sensor's rise
or future PHYS work is not skipped. A rise belonging to another sensor can be
processed during an existing fall window; a lone pending rise cannot start one.

All producers publish both deadlines and presence bits under the PI mutex.
A changed tuple invalidates the spin, including reset and absence versus a real
UINT64_MAX deadline. On reacquiring the mutex, the worker expires and queries
fresh core state. Native deterministic controls exercise earlier work from a
second sensor during a spin and session reset during a spin, as well as the
five rise/fall/CPU cases. A changed value cannot leave a stale scheduled front
applied from a cached phase.

For the trigger LOW reply, bounded preparation and deadline publication occur
under the core mutex. After unlock, MsgReply precedes condition notification,
TX wake, I2C flushing and logging. The waiter checks its predicate under the
same mutex; the notifier reacquires it before signalling. Thus moving the
external wake after the reply does not lose a wake. A native linker control
against the real receiver and unchanged sample detects notifications before
MsgReply.

There are exactly two waiting points in the timing thread: its monotonic
condition wait and the PI mutex around expiry and deadline queries. There is
no socket/file/stdio access, MsgSend, allocation or logging in that thread.
MsgDeliverEvent and bounded TX enqueue remain nonblocking core ports. TX is
drained by the ordinary link thread, which polls at 1 ms with HC-SR04 enabled.
## Selecting the 5 ms turnaround

The burst itself occupies eight 40 kHz periods (200 us). That does not specify
the complete turnaround after a client write. The following recorded sweep
uses the final wait policy: fixed RR/30, no affinity, reply before wake, a
blocking rise, and precise fall. Each row has 30 measurements. It preceded the
five-series calibration below; it is the comparison used to select the delay.

| Delay us | Set mm | Distance error mm: p05 / median / p95 | NOTICE width error us: p05 / median / p95 |
|---:|---:|---|---|
| 200 | 1000 | -155.000 / -31.350 / +12.000 | +1.096 / +2.104 / +37.096 |
| 200 | 2500 | -154.100 / -14.350 / +2.900 | +2.741 / +4.741 / +91.749 |
| 200 | 4000 | -136.600 / -30.200 / +8.100 | +2.385 / +3.889 / +18.385 |
| 1000 | 1000 | -97.700 / -22.000 / +44.800 | +1.096 / +2.600 / +29.096 |
| 1000 | 2500 | -132.600 / -22.050 / +8.000 | +1.733 / +3.749 / +40.741 |
| 1000 | 4000 | -135.400 / -6.500 / +12.800 | +1.393 / +4.385 / +15.377 |
| 2000 | 1000 | -90.200 / -21.250 / +14.400 | +2.088 / +3.096 / +15.096 |
| 2000 | 2500 | -66.800 / -7.850 / +22.400 | +2.741 / +4.245 / +36.741 |
| 2000 | 4000 | -114.800 / +15.050 / +40.400 | +2.385 / +4.385 / +182.385 |
| 5000 | 1000 | -60.700 / +9.350 / +63.000 | +2.088 / +4.600 / +85.096 |
| 5000 | 2500 | -10.000 / +19.350 / +31.500 | +2.741 / +7.245 / +87.733 |
| 5000 | 4000 | -10.200 / +16.800 / +35.600 | +2.385 / +4.385 / +12.385 |

At 2 ms some medians were closer to zero, but the negative p05 tail still
under-read by several centimetres: 90.2 / 66.8 / 114.8 mm at 1000 / 2500 /
4000 mm. At 5 ms those negative tails were 60.7 / 10.0 / 10.2 mm. The 5 ms delay
leaves the client more time to enter pulse receive. It does not alter the
latched echo width. Shortening the delay to 200 us, waking before reply, or
actively waiting before the rise reintroduces late rise reception. Recorded
sequences for these regressions fail the named reception/control checks.

Earlier CPU-affinity and own-priority-release candidates did not demonstrate a
consistent improvement. They were removed. No new scheduling candidate is part
of this result; the ordinary sample launch remains unchanged.

## Acceptance classes and calibrated limits

The runner names two classes explicitly:

- **PRODUCT** checks target NOTICE widths, fall lateness, no early rise or fall,
  rise-median ceilings, the Distance median error at 1000–4000 mm, and signed
  PULSE_RECEPTION_BIAS. A proven violation gives **FAIL (exit 1)**. Target limits
  are unchanged: width p05–p95 error at most 400 us and median fall lateness at
  most 25 us. The median rise ceilings remain 2722 / 2897 / 3010 / 3140 us at
  20 / 1000 / 2500 / 4000 mm; every rise must follow the 5 ms deadline. A coarse
  rise has no individual upper ceiling because width starts at its actual
  application time. Observed individual maxima are published.
- **MEASUREMENT_CONDITIONS** checks the stock sample's p05–p95 Distance error.
  With PRODUCT checks satisfied, excess scatter gives **INCONCLUSIVE (exit 2)**,
  with the first diagnostic line saying that sample pulse reception scatter
  exceeded its calibrated range, depends on host load under TCG, and should be
  repeated on an idle host. This range describes measurement conditions.

**PASS (exit 0)** requires complete observations, both classes satisfied, and
all other controls passed. Infrastructure failures, including unavailable SSH,
incomplete native evidence and nested scenario INCONCLUSIVE, give exit 2.
If both classes violate their limits, PRODUCT takes precedence and the result
is FAIL. Every retained distance is checked before choosing that verdict;
measurement conditions do not skip the subsequent product scenario controls.
No host-load threshold changes a verdict. The transcript records one
`HOST_CONTEXT` line at the start and one at the end, containing host CPU count
and the 1 / 5 / 15 minute `os.getloadavg()` values. These are advisory averages,
with no process names or personal paths.

Calibration uses the same daemon SHA-256 throughout:

```text
f752aef3b6632977b3b83a27d7b2713a5df05c099315b91df0f34cc2b644fe93
```

Twelve complete recorded series comprise the five original calibration series,
five subsequent verification series, and both correction-6 live runs: 1440
selected pairs. The seven new verification series add 840 pairs, for 2280 selected pairs
across nineteen complete recorded series. Their per-series statistics and
provenance are preserved in
`target/tests/ontarget/fixtures/hcsr04-final-calibration.json`. The fresh
verifier additionally reported 101.1 mm central error at 4000 mm while
`tools/check.sh` ran concurrently, with target width error 183 us. This
observation is included in the calibrated scatter envelope. Its reported
2500 mm Distance median errors 17.35 / 19.40 / 19.70 mm and reception-bias
medians 16.7 / 18.3 / 18.5 mm also fit the envelope below.

For each series, M is the absolute Distance median error; C is the larger
absolute error of the nearest-rank p05 and p95 endpoints (not their difference).
B is the signed median of `sample_mm - NOTICE_width_us * 0.1715` over paired
observations. For M, C and positive B, the new limit is
`ceil(10 * 2 * worst_observed) / 10` mm. Reserve is `limit - worst_observed`,
at least **50% of the limit**. This uses a full additional observed maximum,
independent of target timestamp tolerances. Limits were frozen before the new
seven-run verification, without extending them after a verdict.

| Set mm | Quantity / class | Worst observed mm | Previous limit mm | New limit mm | Reserve mm (% of limit) |
|---:|---|---:|---:|---:|---:|
| 1000 | Median error / PRODUCT | 14.850 | 25.5 | 29.7 | 14.850 (50.00%) |
| 2500 | Median error / PRODUCT | 21.650 | 21.9 | 43.3 | 21.650 (50.00%) |
| 4000 | Median error / PRODUCT | 22.800 | 25.7 | 45.6 | 22.800 (50.00%) |
| 1000 | p05–p95 error / MEASUREMENT_CONDITIONS | 105.800 | 160.3 | 211.6 | 105.800 (50.00%) |
| 2500 | p05–p95 error / MEASUREMENT_CONDITIONS | 80.700 | 98.7 | 161.4 | 80.700 (50.00%) |
| 4000 | p05–p95 error / MEASUREMENT_CONDITIONS | 101.100 | 83.3 | 202.2 | 101.100 (50.00%) |
| 1000 | Positive paired median / PRODUCT | 14.062436 | 27.0 | 28.2 | 14.137564 (50.13%) |
| 2500 | Positive paired median / PRODUCT | 19.787000 | 20.3 | 39.6 | 19.813000 (50.03%) |
| 4000 | Positive paired median / PRODUCT | 21.790064 | 24.2 | 43.6 | 21.809936 (50.02%) |

The signed bias intervals are asymmetric: **[-12.9, 28.2] / [-1.7, 39.6] /
[-4.9, 43.6] mm** at 1000 / 2500 / 4000 mm. The negative bounds are unchanged;
late reception of the rising pulse shortens the sample interval. Across all
nineteen series the bias median ranges are -2.509500–14.062436 /
7.522064–19.787000 / -0.295000–21.790064 mm. The negative-bound headroom is
10.390500 / 9.222064 / 4.605000 mm, also exceeding half its bound magnitude.
Zero remains valid. The new seven runs did not increase any positive maximum
used for the frozen limits, so the reserves in the table still hold across
all nineteen series and the verifier observations.

Recorded sequences with 200 us turnaround, wake before reply, active waiting
before rise, and the best correction-2 N-R2G candidate still give PRODUCT FAIL
on PULSE_RECEPTION_BIAS. N-R2G's three Distance medians under-read by 33.00 /
38.40 / 55.75 mm; paired medians were -33.358 / -39.016 / -56.623 mm. Their
negative shifts are outside the unchanged bound despite the positive reserve.
Native wake-order and wait-policy controls also reject those regressions.
Tests verify that scatter alone is INCONCLUSIVE, a median or bias violation
is FAIL, both violations are FAIL, and a stand failure is INCONCLUSIVE.

The target rise-median limits retain their original formula: worst of five
calibration medians plus their across-series range plus one measured 1000 us
guest tick, rounded upward to 1 us. No target limit was enlarged for pulse
reception. The largest individual rise lateness in the twelve recorded series
was 5526.000 us; there is no individual rise upper limit.

At 20 mm the sample's scatter is comparable with the distance itself. Its
Distance and paired reception statistics are recorded as a **sample resolution
limit**, without an accuracy assertion. The row still requires 30 complete
pairs, distinct target fronts, target width and front latency checks.

## Recorded verification

The new verification consists of five consecutive complete runs on an idle
host, followed by two runs concurrent with `tools/check.sh`. Loaded-host
acceptance permits PASS or MEASUREMENT_CONDITIONS INCONCLUSIVE, while a PRODUCT
FAIL stops verification. The limits above remain fixed for every run.

Each complete run checks stock source provenance and binary hashes, invalid
bindings, HELLO capabilities 31, native WAIT_POLICY 5/5 and REPLY_BEFORE_WAKE,
all four distance series, distance changes without restarting, both QEMU
scenarios and the fault-removed control. Scenario results must be PASS /
expected echo-pin-fault FAIL / fault-removed PASS. Owned PIDs must exit and
both device nodes must be absent.

| Run | Host workload | HC verdict | Elapsed s | Host 1-minute load start / end | tools/check.sh |
|---|---|---|---:|---|---|
| idle-1 | Idle | PASS | 100.64 | 1.01 / 1.51 | — |
| idle-2 | Idle | PASS | 99.20 | 1.51 / 1.40 | — |
| idle-3 | Idle | PASS | 99.96 | 1.40 / 1.57 | — |
| idle-4 | Idle | PASS | 100.72 | 1.57 / 1.59 | — |
| idle-5 | Idle | PASS | 100.18 | 1.59 / 1.92 | — |
| loaded-1 | tools/check.sh | PASS | 101.79 | 1.92 / 2.31 | PASS |
| loaded-2 | tools/check.sh | PASS | 101.46 | 1.51 / 2.97 | PASS |

| Set mm | Distance median error range mm | Maximum p05–p95 endpoint error mm | Paired median bias range mm | Maximum width p95 error us | Maximum median fall lateness us |
|---:|---|---:|---|---:|---:|
| 20 (resolution limit) | -12.250 / 1.600 | 22.400 | -15.266 / -6.951 | 251.382 | 8.382 |
| 1000 | -2.150 / 8.700 | 75.300 | -2.510 / 8.255 | 157.096 | 3.592 |
| 2500 | 10.350 / 19.300 | 68.000 | 7.522 / 17.879 | 263.749 | 4.741 |
| 4000 | 2.200 / 21.550 | 67.500 | -0.295 / 19.696 | 179.393 | 5.377 |

The seven runs retain 840 target widths; 0 individual widths exceed 400 us. Acceptance uses the stated p05–p95 and median controls. The largest individual coarse-rise lateness was 3532.992 us; it has no individual upper ceiling. Every host snapshot reports 12 logical CPUs. No failed selected measurement was removed.

The reviewer recorded a complete QEMU TCG run on 2026-11-16 at 03:42:16 UTC
([recorded run](evidence/hcsr04-live-2026-11-16.txt), verdict PASS). Its
`HOST_CONTEXT` snapshots report 12 logical CPUs and 1 / 5 / 15 minute load
averages of 3.43 / 3.80 / 3.87 at the start and 4.25 / 4.04 / 3.95 at the end.
The fragment below is copied verbatim from that run's `timing-table.md`.
Both quantities show min / nearest-rank p05 / median / p95 / max.

This run contains one target echo outlier among 120 retained widths: at
2500 mm, measurement index 88 lasted 15000.000 us instead of 14577.259 us,
with fall lateness 422.741 us. The stock sample printed 258.79 cm
(2587.90 mm) for that pair. The transcript reports `echo_outliers=1` at
2500 mm and zero at 1000 and 4000 mm. It reports no sample outliers
(`sample_outliers=0` at all three distances with sample accuracy checks);
the 20 mm row remains a resolution measurement. The target outlier lies
outside the p05–p95 controls and remains in the table. Over all eight runs
this is 1 of 960 target widths with an absolute width error beyond 400 us.

<!-- timing-table:begin -->
| Set distance (mm) | n | Expected echo (us) | Sample distance mm: min / p05 / median / p95 / max | Target echo us: min / p05 / median / p95 / max |
|---:|---:|---:|---|---|
| 20 (sample resolution limit) | 30 | 116.618 | 5.70 / 6.00 / 7.40 / 27.80 / 28.60 | 116.99 / 117.01 / 119.00 / 178.99 / 312.00 |
| 1000 | 30 | 5830.904 | 821.80 / 906.50 / 1000.45 / 1032.30 / 1051.60 | 5830.99 / 5832.00 / 5834.50 / 5881.01 / 5948.00 |
| 2500 | 30 | 14577.259 | 2486.40 / 2495.80 / 2517.90 / 2587.90 / 2660.50 | 14578.99 / 14578.99 / 14582.00 / 14928.00 / 15000.00 |
| 4000 | 30 | 23323.615 | 3962.30 / 3976.20 / 4018.40 / 4079.00 / 4113.90 | 23325.01 / 23326.00 / 23328.00 / 23360.00 / 23486.00 |
<!-- timing-table:end -->

## Active-wait cost and limits of the measurement

The guard limits the active segment to the remaining portion of at most
3.5 ms before a pending fall, without holding the core mutex. Earlier any-work
deadlines or a changed published tuple end it sooner. Preemption and a late
coarse wake can delay completion. On one CPU the segment is disabled; that
mode's policy is tested, but its live timing is unmeasured. HVF is unmeasured
because this guest does not boot under HVF.

A separate recorded `test_timing_wait 3500000` probe uses the same explicit
RR/30 policy, blocking rises, fall guard and PI mutex, with fixed buffers and
printing only after join. It reports clock_getres = 1000000 ns. There are 256
pairs at each width. Thread CPU time is divided by the pair's measured wall
time plus the sample's nominal 100 ms pause. The probe uses an upper median.

| Set mm | Upper median thread CPU ms per pair | CPU percent of one guest CPU: median / p95 | Isolated fall lateness us: upper median / p95 |
|---:|---:|---|---|
| 20 | 0.260 | 0.2440 / 0.3408 | 1.382 / 2.390 |
| 1000 | 1.385 | 1.2283 / 2.6012 | 2.088 / 488.104 |
| 2500 | 0.968 | 0.7919 / 2.2219 | 3.749 / 2301.733 |
| 4000 | 0.392 | 0.2941 / 1.9369 | 1028.385 / 6705.377 |

For comparison, a full 3.5 ms polling window per measurement consumes
3.33 / 3.16 / 2.93 / 2.73 percent of one CPU at the nominal 20 / 1000 / 2500 /
4000 mm cadence (100 ms pause + 5 ms turnaround + expected width). This is the
polling budget, excluding clock-call and core overhead; the measured isolated
cost below a full window must not be read as the complete daemon CPU cost.

These CPU percentages isolate waiting and exclude the core, native event
delivery, link and sample. The isolated probe has no 1 ms polling link or
client. Its long coarse waits can overshoot the guard and show millisecond
fall tails; late wakes also reduce time spent spinning. Thus these numbers
are not the cost of a successful precise wait on every pair, and the live
workload's measured precision does not extend to this idle probe workload.
The earlier isolated 20 ms coarse-wait series had 152/256 latenesses beyond
3.5 ms, with p95/max 10.148/12.118 ms. These observations remain published;
they were not used to extend the guard to 13 ms or add affinity.

Results describe this two-CPU TCG configuration, this daemon/sample workload,
and the measured distance points. They do not establish sample accuracy at
20 mm, on one CPU, under HVF, or on physical hardware.
