# remote-jobs

Agents work inside a sandboxed VM (2 CPUs, about 3 GB RAM, no GPU). This repo lets them run heavy experiments on stronger hosts: the Mac (M1, MPS GPU) and any SSH-reachable Linux server (CUDA or CPU). Each project lists the hosts it may use, and jobs are placed on them by device and free capacity.

It covers four things:
1. **Ship code** at an exact commit. Submodules are included, and nothing has to be pushed to GitHub. The host builds each commit once and caches the build.
2. **Run jobs** of any kind: training, sweeps, CPU-heavy computations, or one-off scripts.
3. **Monitor** jobs: state, logs, a blocking wait.
4. **Fetch results**, however large. Fetching is resumable and verified by checksum, and provenance is recorded.
5. **Place jobs** across a project's hosts, with GPUs, CPUs and memory allocated from each job's estimates.

```
VM (agents)                                     Host (Mac or Linux server: user gpuworker)
rjob submit job.toml ──ssh (key locked to run-job)──► ~/rjob/mirrors/<repo>.git    (git bundles)
                                                      ~/rjob/builds/<repo>@<key>/  (worktree + .venv, cached)
rjob status|logs|wait|list|cancel|info               ~/rjob/jobs/<id>/            (work/, log, state, provenance)
rjob fetch <id>  ◄── manifest + checksummed tar ───── scheduler: GPU ids, CPU slots, mem_gb; FIFO
  → <runs_dir>/<id>/{outputs/,provenance.json,manifest.json,log.txt}

project rjob.toml: [[hosts]] mac, gpuserver, ...  → submit places the job; later commands use the recorded host
```

## Quick use (from the VM)

```bash
rjob submit examples/pb-smoke            # resolves SHAs, pushes missing commits, queues; prints a job id
                                         # (starts a stopped power = "on-demand" host it picks; --no-start: never)
rjob submit job.toml --idempotency-key K # a retry with the same key and spec prints the same id and starts nothing
rjob status <id>                         # {"state": "queued|building|running|done|failed|cancelled|timeout|dead", ...}
rjob logs <id> 50
rjob wait <id> --interval 60             # exits 0 iff the job finished with state "done"
rjob fetch <id> [--include '*.json']     # → <runs_dir>/<id>/; re-run to resume or verify; --start: start a stopped cloud host
rjob list [--all] | rjob info | rjob cancel <id>
rjob hosts                               # capacity, load, cost/h and max_hours of every project host
rjob cost [--since YYYY-MM-DD] [--host H]  # hours and cost of recorded jobs, per job and per host
rjob power status|start|stop|hold ...    # cloud hosts: state, start, stop once idle, keep up (docs/power.md)
rjob put-data big_input.json             # upload once per host (content-addressed); submit uploads [data] to the placed host itself
rjob cleanup job <id> [--force] | rjob cleanup builds 30
```

## Idempotent submit (for orchestrators)

`rjob submit --idempotency-key KEY` makes retries safe after crashes and lost responses:

- **Same key, same spec.** The existing job id is printed on stdout (exit 0), whatever the job's state. Nothing is shipped, queued or started. A note goes to stderr.
- **Same key, another spec.** The submit is refused with **exit 3**; retrying cannot help. The spec is the resolved job (full SHAs, data sha256, resources, argv, runs_dir) plus the sha256 of each `run.files` overlay; the branch name does not count.
- **Where the key lives.** The host records it with the job (`keys/` and the job's `state.json`; never `job.json` or `provenance.json`) and checks it under the scheduler lock, so concurrent submits collapse to one job. Before it ships anything, the client pins key → host in `~/.local/state/rjob/keys/`, so a retry goes to the same host even though placement would now pick another. Without a pin, the client asks the reachable project hosts (`find-key`); a stopped or unreachable host is named in a warning.
- **Keys.** Letters, digits and `._:-`, first a letter or digit, at most 128 characters; unique per host (use UUIDs). `rjob cleanup job ID` frees the key.
- **Old runners.** A keyed submit to a host whose `run_job.py` predates keys is refused before anything is sent: re-run `host/install.sh` there. Without a key nothing changes.

- **Dry run.** With a key, `--dry-run` also asks the chosen host, as the real submit would: a runner without keys fails with exit 2, an unreachable host with exit 75. A stopped on-demand host is not started for this; a note says it was not checked. `idempotency key K is new` on stderr together with exit 0 means that no job was queued under the key. It is also printed when an earlier submit failed without a clear answer, once the host that submit went to says it has no such job. It is not printed while that host is off, or while another submit with the key is in progress on this VM (a note says so), or with `--strict-key` when a host was not asked. A dry run changes nothing; a submit with the same key waits until it ends.
- **`--strict-key`.** Without a pin (the VM's state was lost), a stopped or unreachable host could hold the key's job, and by default the client only warns. With `--strict-key` it starts a stopped `power = "on-demand"` host and asks it, and exits 75 if a host can't be asked (unreachable, or stopped with `--no-start`). Starting a host costs money even when the job then runs elsewhere, so pass the flag on retries, not on the first submit.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | OK |
| 1 | `wait`: the job ended, but not `done`; `fetch`: checksum mismatch; unexpected errors |
| 2 | Usage, job spec or setup error (a missing file, a bad key, a runner that needs `install.sh`): retrying can't help |
| 3 | Idempotency key already used with another spec |
| 4 | The job's host is a cloud host that is stopped or stopping; its outputs are still on its disk (`rjob power start`, `rjob fetch ID --start`) |
| 5 | The host does not answer and its cloud state could not be read (sign-in, network) |
| 6 | No such job |
| 75 | Try again later: ssh failure, host unreachable, stopping or not up yet |

`submit` reports 4 and 5 as 75, so 75 is the only code on which to retry a submit (with the same key). It checks the job spec locally before it asks, starts or sends anything to a host. `capjob` has its own codes (below); its 75 means "killed, draft left".

## Local runs: `capjob` (memory cap + rjob fallback)

Local runs on the VM go through `capjob`, so that a runaway job is killed instead of the desktop session or the agent terminals. On 2026-10-15/16 an unbounded 6-worker job got Maestri killed by the kernel OOM killer twice.

```bash
capjob [--mem 2G] [--swap 1G] [--cpus 2] [--out DIR] [--rjob JOB.toml] [--no-fallback] -- CMD ...
```

- **The cap.** CMD runs in its own systemd user scope with `MemoryMax`, `MemorySwapMax` and `CPUQuota`, and with `oom_score_adj` 1000. Thread variables (`OMP_NUM_THREADS`, `MKL_…`, `OPENBLAS_…`, `RAYON_…`, `RJOB_CPUS`) default to `--cpus`.
- **The fallback when the job is killed** (SIGKILL: its cap, or a system OOM):
  1. With `--rjob JOB.toml`, that spec is submitted.
  2. Otherwise a `job.toml` is generated under `<project>/jobs/capjob/<name>-<stamp>/`. `<project>` is the nearest `rjob.toml` above the cwd, else `$RJOB_PROJECT`, else `~/Research/challenge-gen`. The spec is submitted automatically when it is safe: CMD runs in a git repo with a clean tree, `--out` names the results directory, and no argument is an absolute path outside the repo.
  3. Otherwise the draft is left there for the user to finish and submit.
- **Exit codes:** the job's own code when it finishes; **75** = killed, draft left (action needed); **76** = killed and submitted (the job id is printed on stdout). `CAPJOB:` lines on stderr are for agents to parse.

## Hosts and projects

Hosts are SSH aliases (`~/.ssh/config`), each with its own key locked to `run-job`. A project lists its hosts in an `rjob.toml` in the project directory, e.g. `~/Research/challenge-gen/rjob.toml` (template: `examples/project-rjob.toml`):

```toml
runs_dir = "runs"                       # project default, relative to this file
[[hosts]]                               # order = preference
alias = "mac"
devices = ["cpu", "mps"]                # optional; otherwise learned from `rjob info`
max_hours = 2                           # optional: longest timeout_hours this host should take
[[hosts]]
alias = "gpuserver"
devices = ["cpu", "cuda"]
cost_per_hour = 2.5                     # optional: price of one host hour, default 0 (free)
```

- **Finding the project file:** `--project <dir|file>`, else `$RJOB_PROJECT`, else `project = "..."` in job.toml, else the nearest `rjob.toml` above job.toml (for other commands: above the current directory).
- **Placing a new job:** `--host`, else `$RJOB_HOST`, else `host = "..."` in job.toml, else the first project host that can run the job's device, has enough GPUs in total and has room now (free GPU ids, CPU slots and memory, empty queue), else the capable host with the shortest queue. Hosts are queried in parallel with a light `info brief`; unreachable ones are skipped. `submit` prints `host: <alias> (<reason>)` on stderr; `--dry-run` places without submitting and reports `host: none` instead of failing when no host can take the job (with an idempotency key it fails as the real submit would: exit 2, or 75 if a host did not answer).
- **Hour limits:** a job counts as `resources.timeout_hours` long (default 24, the host's default). `max_hours` is a preference, not a refusal: placement passes over a host whose `max_hours` is smaller while another capable host is reachable (even a busy one, which then queues the job), and says so in the reason. When no other capable host exists or answers (no other GPU host, the only project host, the others down), the limited host takes the job and the reason says so. The project's host list may change at any time; the rule is evaluated per submit. A pinned host (`--host`, `$RJOB_HOST`, `host = ...`) takes the job with a warning.
- **Costs:** `cost_per_hour` (default 0) is the price of one hour on the host. `submit` prints `cost: <= X` (rate × `timeout_hours`, an upper bound) for paid hosts, and the local record keeps the rate. `rjob cost` prices each recorded job by the hours it held its host (start, build included, to finish; to now while running) and sums per host. Each job is charged the full host rate, so concurrent jobs on one host overstate the bill; the hosts' own invoices are the real cost.
- **Without a project file** a new job goes, as before, to `--host`, else `$RJOB_HOST`, else `mac`.
- **Commands on a job id** (`status`, `logs`, `wait`, `fetch`, `cancel`, `provenance`, `manifest`, `cleanup job`) use the host recorded at submit in `~/.local/state/rjob/jobs.jsonl`; `--host` overrides. A job missing from the record goes to `$RJOB_HOST`, else the project host that knows its id, else `mac` (as before multi-host).
- `--host` and `--project` may come before or after the command.

## Job spec (`job.toml`)

```toml
name = "pb-dehn-gated-01"
runs_dir = "~/Research/challenge-gen/runs"   # where `rjob fetch` puts results

[code]                                       # omit for a self-contained script job
path = "~/Research/challenge-gen/b25_pyproject_agentic"   # local checkout; must be clean
# rev = "HEAD"                                # default; the client resolves to a full SHA
# build_steps = [["uv","sync","--frozen"]]    # default for uv projects: deps, then `uv pip install -e .`
[code.submodules."cpp/tcgraph"]              # optional: override the submodule pin
sha = "main"                                 # any rev in the local submodule checkout

[resources]
device = "mps"        # cpu | mps | cuda | gpu (mps or cuda) | auto (GPU if the host has one)
gpus = 1              # GPUs for mps|cuda|gpu|auto jobs (default 1); CUDA hosts expose only these
cpus = 4              # CPU slots; also sets OMP_NUM_THREADS / CMAKE_BUILD_PARALLEL_LEVEL / RJOB_CPUS
mem_gb = 16           # optional memory estimate; schedules against the host's mem_gb budget
timeout_hours = 48

[run]
argv = ["python", "-m", "experiments.pattern_boost.pattern_boost_main", "run", "configs/x.yaml"]
files = ["configs/x.yaml"]     # paths relative to job.toml, overlaid into the work dir
outputs = "output"             # directory under the work dir that is returned

[data]                         # large inputs: uploaded once by sha256, symlinked in
"data/challenges.json" = "~/data/challenges.json"
```

**Rules**
- **Exact commits only.** The client refuses a dirty working tree, so commit experimental code on a branch first. The SHAs that are actually used are recorded in `provenance.json`.
- **Declared paths** (`run.files`, `[data]` names, `run.outputs`, submodule paths) are relative, use only letters, digits and `._/+=@,-`, and must not collide (an input listed twice, or used as a directory by another path). `submit` and `--dry-run` check them locally before a host is asked or started, and the host checks them again before it queues the job, so a bad path exits 2 and never costs a build.
- **Output file names** are chosen by the job while it runs, so they can only be checked when it ends. Any printable ASCII name works (spaces and `|` too), except a backslash, a part that starts or ends with a space, or a path over 400 characters. Names that differ only in case (`a.txt` and `A.txt`, or a file `a` next to `A/b`) are refused too, all of them, because on a case-insensitive drive one would overwrite the other; folders that differ only in case are fine. A job that leaves refused names (also non-ASCII or control characters) ends `failed` instead of `done`, with the names in the `error` field of `rjob status`. `rjob fetch` then gets the valid files, warns about the rest and exits 0; the rest stay on the host, and `rjob cleanup job ID` refuses to delete them without `--force`. Quote names with spaces or `|` in a shell.
- **The work directory** mirrors the build tree through symlinks, so relative paths such as `configs/` and `data/` keep working. Overlaid files, data and `outputs` are real files and directories. Jobs never modify the shared build.
- **Interpreter.** `python` in `argv` runs the build's `.venv`; for jobs without `[code]` it runs the host's default venv.
- **Environment.** Jobs see `RJOB_JOB_ID`, `RJOB_DEVICE`, `RJOB_CPUS`, `RJOB_GPU_IDS` and `PYTORCH_ENABLE_MPS_FALLBACK=1`. On CUDA hosts `CUDA_VISIBLE_DEVICES` holds the job's GPU ids (empty for CPU jobs), so `cuda:0` is the job's first GPU.
- **Estimates.** `cpus`, `gpus` and `mem_gb` are reservations used by the host scheduler, not enforced limits. A job that asks for more CPUs or memory than the host has runs alone; more GPUs than the host has is refused, and so is `gpus = 0` with a GPU device. A host refuses devices it lacks (`cuda` on the Mac, `mps` on Linux).
- **GPU numbering.** CUDA jobs also get `CUDA_DEVICE_ORDER=PCI_BUS_ID`, so CUDA's numbering matches `nvidia-smi` and the ids the scheduler reserved.

## Why not Docker on the Mac?

Docker on macOS runs containers inside a Linux VM, and Metal/MPS is not passed through to it. A PyTorch job in a container on the Mac would therefore run on the CPU only. Mac jobs instead run natively, as builds pinned to a commit SHA.

Linux servers currently use the same native backend (per-SHA worktree + uv venv). A `container` backend (`docker run --gpus all`) and a Slurm scheduler may come later, behind the same job contract: argv, the work dir, outputs and provenance. Details are in [docs/execution-policy.md](docs/execution-policy.md).

## Setup

- Mac: [docs/mac-setup.md](docs/mac-setup.md) covers the worker account, the locked SSH key and the VM client.
- Linux server: [docs/server-setup.md](docs/server-setup.md).
- Paid cloud host: also [docs/power.md](docs/power.md), so the host stops itself (through the provider API) after 30 idle minutes.
- Then add the host's alias to the project's `rjob.toml`.

## Tests

`python3 tests/test_runner.py` runs the full lifecycle without a real host. Section names as arguments run only those (`lifecycle`, `multi_host`, `power`, `start_on_submit`, `nebius`, `idempotency`, `paths`), so sections can run in parallel. A fake `ssh` invokes the forced-command shim exactly as sshd would. The checks cover:
- push, including submodules;
- build caching;
- the overlay;
- the slot queue;
- cancel and timeout;
- data upload;
- resumable fetch;
- provenance;
- rejection of hostile commands;
- multi-host: placement by device and free capacity, spill to the next host, recorded hosts, disjoint GPU ids, memory estimates, and compatibility with runners that predate multi-host;
- autostop (with a fake provider): no stop while jobs run or queue, within the idle window, under a hold or a login; `request-stop`; submits refused while stopping; provider failures; boot restarts queued jobs; the Nebius provider's CLI arguments; the Nebius setup scripts (scoping, re-runs, key handling, least-privilege refusal) against a stub CLI;
- `rjob power`: status, start (idempotent, waits for the runner), stop through the host, hold, the stopped-host hint, power.toml permissions; `vm/nebius-vm-setup.sh`.
- Idempotency keys: one job per key (retry, concurrent submits, done or cancelled jobs), conflicts (exit 3), a retry finding the job on its first host when placement would pick another (pin, lost local state, crash before the answer), stopping hosts, hostile keys, dry runs, cleanup, branch-independent code specs, runners without keys, and no change without a key.
- Paths: bad or colliding declared paths refused before any host is asked, and by the host; output names with spaces and `|` fetched; unfetchable names, and names that differ only in case, fail the job, are skipped by fetch and protected from cleanup.
- Exit codes: spec errors, unreachable and stopping hosts, stopped cloud hosts, unreadable cloud state, unknown jobs; `--strict-key`; keyed dry runs against old, stopped and unreachable hosts.
- Start on submit: a stopped `power = "on-demand"` host is placed and started (not on a dry run or with `--no-start`), a pinned one too; a stopping host is started again after the stop; the `host is stopping` retry; stale stopping markers; `fetch --start`; stale autostop decisions after a boot.

## Security model

- **Locked key.** The VM's key is locked in `authorized_keys` with `restrict,command="~/rjob/bin/run-job"`. Every login runs `run_job.py --ssh`.
- **Command parsing.** The client's command line is parsed against a whitelist of verbs and argument regexes, and is never executed. There is no shell, scp, rsync or forwarding.
- **Code transfer.** Code arrives as git bundles, which must verify and may contain only `refs/rjob/<sha>`.
- **Archive extraction.** Tar extraction uses Python's `data` filter, which rejects absolute paths, `..` and links outside the tree.
- **Autostop (paid hosts).** The root watchdog holds a provider key that may only start and stop its own instance, in a file the worker can't read. It never parses worker-owned files: it asks the runner, run as the worker. The internal `_power-*` verbs are unreachable over SSH. See [docs/power.md](docs/power.md).
- **Residual risk.** Job code is arbitrary and runs as the worker account, which must hold nothing of value (no Apple ID, no keys, no personal files).
