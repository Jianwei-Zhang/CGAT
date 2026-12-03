# MUMmer memory admission canary

`GPM_MUMMER_GATE_MODE` is internal to optimized LGZ collections. Unset or
`legacy` selects the existing gate. `shadow` keeps its admission decisions and
reports forecasts (or why a forecast is unavailable). `adaptive` requires a
fresh, matching Donau grant, a finite **job** memory controller, and a Linux
subreaper in a new session. A shared host/ancestor reading or a launcher-only
headroom number is not permission to signal a worker. Loss of capability stops
optimistic launches. There is no production override for the cgroup proof.

- `arm_probe.py`: from a private ARM **compute job**, record self membership,
  mount roots, accessible and denied counters, scheduler snapshots and jitter
  of the 2 s/5 s readers. A fast `EACCES` is not a successful accounting sample.
- `arm_canary.py`: requires a fresh `adaptive-mummer-canary.*` directory with
  `reference.fa` and `query-input.fa`, MUMmer 4.0.1 on PATH and this checkout's
  `server/tools` on PYTHONPATH. For the rice fixture the reference must exceed
  131,071 bp and both target slices must align. Run only on private copies in
  scratch; the harness creates and removes its own `work/` between modes. It
  refuses to reuse an existing work tree. It compares full coordinates including
  headers, raw numerical keys, and validated full/screen receipts. Timing logs
  and native high-water measurements are diagnostic, not numerical outputs.
- The last arm is **fault injection**, not an alternative site meter. Only in
  that Python process, replace the local accounting snapshot, poll faster, and
  lower the minimum useful private reclaim (2 GiB in the runtime, 128 KiB in
  the small fixture). Synchronize first attempts at launch, check the real native
  executables, and require an acknowledged kill, group exit, removed private
  attempt, retry, and four byte-identical results. No system limits are changed.

The numerical fixtures under `server/tests/fixtures/adaptive_mummer` have no
production cache or sequence data. Run `server.tests.test_grt_mummer_parallel`,
`server.tests.test_grt_mummer_adaptive`, and `server.tests.test_backbone_mode_a_golden`
sequentially in separate cgroup-capped scopes (900M memory, zero swap, one CPU).
The old Mode-A byte fence is kept alongside the trace fixtures. A raw-key match
does **not** make an old engine-qualified aggregate reusable without validation.
