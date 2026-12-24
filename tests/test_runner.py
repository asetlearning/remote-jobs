#!/usr/bin/env python3
"""End-to-end test of client/rjob + host/run_job.py without a real SSH host.

A fake `ssh` runs the forced-command shim exactly as sshd would: the client's
command goes into $SSH_ORIGINAL_COMMAND and HOME points at a scratch host home.
Covers push (incl. submodule), build reuse, submit, queue/slots, wait, fetch
(+ resume, --include), provenance, dirty-tree refusal, cancel, timeout, data
upload and hostile commands; then multi-host: project file, placement by device
and free capacity, recorded hosts, GPU id assignment and memory estimates.
Each ssh alias gets its own host home (home-<alias>).  Run: python3 tests/test_runner.py
[SECTION...], sections: lifecycle multi_host power start_on_submit nebius idempotency paths
(default all; separate processes have separate scratch dirs, so they can run in parallel).
"""
# Created by: Alex Myasnikov
# Date: October 5, 2026
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
TMP = Path(tempfile.mkdtemp(prefix="rjob-test-"))
HOSTHOME = TMP / "home-testhost"
RJOB = [sys.executable, str(REPO / "client/rjob"), "--host", "testhost"]
FAILS = []
OLD_RUNNER_REV = "47b2e83"   # last runner before multi-host (#4); compatibility target


def check(cond, msg):
    print(("ok   " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def sh(*cmd, cwd=None, check_rc=True, env=None, inp=None):
    p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, env=env, input=inp)
    if check_rc and p.returncode != 0:
        raise RuntimeError(f"{cmd}: {p.returncode}\n{p.stdout}\n{p.stderr}")
    return p


def setup_host(home=HOSTHOME, extra="", runner=None):
    b = home / "rjob/bin"
    b.mkdir(parents=True)
    if runner is None:
        shutil.copy(REPO / "host/run_job.py", b)
    else:
        (b / "run_job.py").write_text(runner)
    shutil.copy(REPO / "host/run-job", b)
    (b / "python3").symlink_to(sys.executable)
    base = 'gpu_slots = 1\ncpu_slots = 2\nkeep_awake = false\nuv = "/nonexistent/uv"\n'
    keys = {line.split("=")[0].strip() for line in extra.splitlines()}
    base = "".join(l + "\n" for l in base.splitlines() if l.split("=")[0].strip() not in keys)
    (home / "rjob/config.toml").write_text(base + extra)
    fake = TMP / "fakessh"
    fake.write_text(f'#!/bin/bash\n# fake ssh: $1 = host alias, $2 = command string\n'
                    f'H="{TMP}/home-$1"\n[ -x "$H/rjob/bin/run-job" ] && [ ! -e "$H/DOWN" ] || {{ echo "ssh: unreachable $1" >&2; exit 255; }}\n'
                    f'SSH_ORIGINAL_COMMAND="$2" HOME="$H" exec "$H/rjob/bin/run-job"\n')
    fake.chmod(0o755)
    os.environ["RJOB_SSH"] = str(fake)
    os.environ["RJOB_STATE"] = str(TMP / "state")


def host(cmd: str):
    env = dict(os.environ, SSH_ORIGINAL_COMMAND=cmd, HOME=str(HOSTHOME))
    return subprocess.run([str(HOSTHOME / "rjob/bin/run-job")], env=env, capture_output=True, text=True, input="")


def rjob(*args, check_rc=True):
    return sh(*RJOB, *args, check_rc=check_rc)


def git(repo, *args):
    return sh("git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
              "-c", "protocol.file.allow=always", *args).stdout.strip()


def setup_repos():
    sub = TMP / "subrepo"
    sub.mkdir()
    git(sub, "init", "-q", "-b", "main")
    (sub / "lib.txt").write_text("lib-v1\n")
    git(sub, "add", ".")
    git(sub, "commit", "-qm", "sub v1")
    main = TMP / "mainrepo"
    main.mkdir()
    git(main, "init", "-q", "-b", "main")
    (main / "main.py").write_text(
        "import json, os, pathlib\n"
        "cfg = json.load(open('configs/c.json'))\n"
        "lib = open('ext/sub/lib.txt').read().strip()\n"
        "built = open('built.txt').read()\n"
        "os.makedirs('output/sub', exist_ok=True)\n"
        "open('output/result.txt','w').write(f\"{cfg['msg']} {lib} {built} {os.environ['OMP_NUM_THREADS']}\")\n"
        "open('output/sub/big.bin','wb').write(os.urandom(300000))\n"
        "open('output/summary.json','w').write('{}')\n")
    (main / "configs").mkdir()
    (main / "configs/c.json").write_text('{"msg": "repo-config"}')
    git(main, "add", ".")
    git(main, "commit", "-qm", "main v1")
    git(main, "submodule", "add", "-q", str(sub), "ext/sub")
    git(main, "commit", "-qm", "add submodule")
    return main, sub


def write_spec(d: Path, text: str, files: dict | None = None) -> Path:
    d.mkdir(parents=True, exist_ok=True)
    (d / "job.toml").write_text(text)
    for name, body in (files or {}).items():
        p = d / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body)
    return d / "job.toml"


def wait_state(job_id, states, timeout=60):
    t0 = time.time()
    while time.time() - t0 < timeout:
        st = json.loads(rjob("status", job_id).stdout)
        if st["state"] in states:
            return st
        time.sleep(0.3)
    return st


def load_client():
    from importlib.machinery import SourceFileLoader
    from importlib.util import module_from_spec, spec_from_loader
    spec = spec_from_loader("rjob_client", SourceFileLoader("rjob_client", str(REPO / "client/rjob")))
    mod = module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def multi_host():
    """Two hosts: macx (mps, 1 GPU, 2 CPU slots) and gpux (cuda, GPUs 0+1, 4 CPU slots, 10 GB)."""
    setup_host(TMP / "home-macx", 'devices = ["cpu", "mps"]\n')
    setup_host(TMP / "home-gpux", 'devices = ["cpu", "cuda"]\ngpu_ids = [0, 1]\ncpu_slots = 4\nmem_gb = 10\n')
    proj = TMP / "proj"
    proj.mkdir()
    (proj / "rjob.toml").write_text('runs_dir = "runs"\n[[hosts]]\nalias = "macx"\n[[hosts]]\nalias = "gpux"\n'
                                     '[[hosts]]\nalias = "deadhost"\n')
    bare = [sys.executable, str(REPO / "client/rjob")]

    def rj(*args, check_rc=True, cwd=None):
        return sh(*bare, *args, check_rc=check_rc, cwd=cwd)

    sleeper = ("import os, time\nos.makedirs('outputs', exist_ok=True)\n"
               "print('ORDER=' + os.environ.get('CUDA_DEVICE_ORDER', '<unset>'), flush=True)\n"
               "print('CVD=' + os.environ.get('CUDA_VISIBLE_DEVICES', '<unset>'), flush=True)\n"
               "time.sleep(float(open('t').read()))\n")

    def spec(name, res, t="30", extra=""):
        return write_spec(proj / "jobs" / name, f'name = "{name}"\n{extra}[resources]\n{res}\n'
                          '[run]\nargv = ["python", "main.py"]\nfiles = ["main.py", "t"]\n',
                          {"main.py": sleeper, "t": t})

    def host_of(r):
        return r.stderr.split("host: ", 1)[1].split()[0] if "host: " in r.stderr else None

    def cvd(jid, timeout=20):
        t0 = time.time()
        while time.time() - t0 < timeout:
            out = rj("logs", jid).stdout
            if "CVD=" in out:
                return out.split("CVD=", 1)[1].split()[0] if out.split("CVD=", 1)[1].strip() else ""
            time.sleep(0.3)
        return None

    # placement by device
    check(host_of(rj("submit", str(spec("p-cuda", 'device = "cuda"')), "--dry-run")) == "gpux", "cuda job placed on cuda host")
    check(host_of(rj("submit", str(spec("p-mps", 'device = "mps"')), "--dry-run")) == "macx", "mps job placed on mps host")
    check(host_of(rj("submit", str(spec("p-cpu", "cpus = 1")), "--dry-run")) == "macx", "cpu job placed on first host")
    r = rj("submit", str(spec("p-mps-gpux", 'device = "mps"')), "--host", "gpux", check_rc=False)
    check(r.returncode != 0 and "not available" in r.stderr, "host rejects a device it lacks")
    r = rj("submit", str(spec("p-3gpu", 'device = "cuda"\ngpus = 3')), "--host", "gpux", check_rc=False)
    check(r.returncode != 0 and "GPUs" in r.stderr, "host rejects more GPUs than it has")
    r = rj("submit", str(spec("p-0gpu", 'device = "cuda"\ngpus = 0')), "--host", "gpux", check_rc=False)
    check(r.returncode != 0 and "gpus >= 1" in r.stderr, "host rejects gpus = 0 for a GPU device")
    r = rj("submit", str(spec("p-3gpu-place", 'device = "cuda"\ngpus = 3')), "--dry-run")
    check("host: none" in r.stderr and "only 2 GPUs" in r.stderr, "placement skips hosts with too few GPUs in total")
    r = rj("submit", str(spec("p-3gpu-place", 'device = "cuda"\ngpus = 3')), check_rc=False)
    check(r.returncode != 0 and "no project host" in r.stderr, "real submit fails when no host can ever run the job")
    r = sh(*bare, "submit", str(spec("p-env", "cpus = 1")), "--dry-run", env=dict(os.environ, RJOB_HOST="gpux"))
    check(host_of(r) == "gpux", "$RJOB_HOST outranks the project file")
    dead = proj / "dead.toml"
    dead.write_text('[[hosts]]\nalias = "deadhost"\n[[hosts]]\nalias = "deadhost2"\n')
    r = rj("--project", str(dead), "submit", str(spec("p-dead", "cpus = 1")), "--dry-run", check_rc=False)
    check(r.returncode == 0 and "host: none" in r.stderr and "unreachable" in r.stderr,
          "dry run with every host down reports instead of failing")
    check(host_of(rj("submit", str(spec("p-pin", "cpus = 1", extra='host = "gpux"\n')), "--dry-run")) == "gpux",
          "job.toml host pins placement")

    # per-host max_hours and cost_per_hour (project file only; hosts unchanged)
    cost = proj / "cost.toml"
    cost.write_text('runs_dir = "runs"\n[[hosts]]\nalias = "macx"\nmax_hours = 2\n'
                    '[[hosts]]\nalias = "gpux"\ncost_per_hour = 1.5\n')
    cp = ("--project", str(cost))
    check(host_of(rj(*cp, "submit", str(spec("h-short", "cpus = 1\ntimeout_hours = 2")), "--dry-run")) == "macx",
          "job within max_hours stays on the first host")
    r = rj(*cp, "submit", str(spec("h-long", "cpus = 1\ntimeout_hours = 3")), "--dry-run")
    check(host_of(r) == "gpux" and "macx: max_hours 2 < timeout_hours 3" in r.stderr,
          "job longer than max_hours skips that host, with the reason")
    check(host_of(rj(*cp, "submit", str(spec("h-default", "cpus = 1")), "--dry-run")) == "gpux",
          "no timeout_hours counts as the host default (24 h)")
    r = rj(*cp, "submit", str(spec("h-mps", 'device = "mps"\ntimeout_hours = 3')), "--dry-run")
    check(host_of(r) == "macx" and "no capable host within max_hours" in r.stderr,
          "long mps job with no other mps host still goes to the limited host, with the reason")
    alt = proj / "alt.toml"
    alt.write_text('[[hosts]]\nalias = "macx"\nmax_hours = 2\n[[hosts]]\nalias = "deadhost"\n')
    r = rj("--project", str(alt), "submit", str(spec("h-alt-dead", "cpus = 1\ntimeout_hours = 3")), "--dry-run")
    check(host_of(r) == "macx" and "deadhost: unreachable" in r.stderr,
          "unreachable alternative: the limited host takes the long job")
    r = rj(*cp, "submit", str(spec("h-pin", "cpus = 1\ntimeout_hours = 3")), "--host", "macx", "--dry-run")
    check(host_of(r) == "macx" and "warning: macx is pinned although max_hours 2" in r.stderr,
          "--host overrides max_hours, with a warning")
    r = rj(*cp, "submit", str(spec("h-cost", "cpus = 1\ntimeout_hours = 3")), "--dry-run")
    check("cost: <= 4.50 (1.5/h x timeout_hours 3)" in r.stderr, "submit prints the cost bound")
    check("cost:" not in rj(*cp, "submit", str(spec("h-free", "cpus = 1\ntimeout_hours = 1")), "--dry-run").stderr,
          "free hosts print no cost line")
    one = proj / "one.toml"
    one.write_text('[[hosts]]\nalias = "macx"\nmax_hours = 2\n')
    r = rj("--project", str(one), "submit", str(spec("h-one", "cpus = 1\ntimeout_hours = 3")), "--dry-run")
    check(host_of(r) == "macx" and "max_hours 2 < timeout_hours 3, no other host" in r.stderr,
          "single-host project: the only host takes a long job, with the reason")
    check("warning" not in r.stderr, "no pin warning when the host was not pinned")
    for bad in ("cost_per_hour = -1", 'cost_per_hour = "free"', "max_hours = 0"):
        one.write_text(f'[[hosts]]\nalias = "macx"\n{bad}\n')
        r = rj("--project", str(one), "submit", str(spec("h-bad", "cpus = 1")), "--dry-run", check_rc=False)
        check(r.returncode != 0 and "must be a number" in r.stderr, f"bad host field rejected: {bad}")
    lines = {l.split("\t")[0]: l.split("\t") for l in rj(*cp, "hosts").stdout.splitlines()}
    check(lines["gpux"][-2:] == ["1.5", "-"] and lines["macx"][-2:] == ["0", "2"], "rjob hosts shows cost/h and max_hours")
    paid = rj(*cp, "submit", str(spec("h-paid", "cpus = 1\ntimeout_hours = 3", t="1"))).stdout.strip()
    wait_state_any(rj, paid, {"done"})
    rec_paid = [json.loads(l) for l in (TMP / "state/jobs.jsonl").read_text().splitlines() if paid in l][0]
    check(rec_paid["cost_per_hour"] == 1.5, "record keeps the cost rate")
    out = rj("cost", "--host", "gpux").stdout
    row = next(l.split("\t") for l in out.splitlines() if l.startswith(paid))
    check(row[3] == "done" and row[5] == "1.5" and 0 <= float(row[6]) < 0.01, f"rjob cost prices a finished job {row}")
    check(any(l.startswith("total\tgpux\t") for l in out.splitlines()), "rjob cost totals per host")
    check(len(rj("cost", "--since", "2099-01-01").stdout.splitlines()) == 1, "rjob cost --since filters")
    rj("cleanup", "job", paid)
    cl = load_client()
    check(cl.busy_hours({"started": "2026-10-21T10:00:00+0000", "finished": "2026-10-21T11:30:00+0000"}) == 1.5,
          "busy hours from the host's timestamps")
    check(cl.busy_hours({"started": "yesterday"}) is None and cl.busy_hours({}) is None,
          "unparsable or missing start leaves a job unpriced")

    # spill: fill macx's CPU slots, next CPU job goes to gpux; runs_dir from project
    full = rj("submit", str(spec("fill-mac", "cpus = 2"))).stdout.strip()
    wait_state_any(rj, full, {"running"})
    r = rj("submit", str(spec("spill", "cpus = 1")))
    spill = r.stdout.strip()
    check(host_of(r) == "gpux", f"placement spills to the next host when the first is full ({host_of(r)})")
    check(cvd(spill) == "", "cpu job on a cuda host sees no GPUs")
    rec = load_client()
    check(json.loads(rj("status", spill).stdout)["state"] in ("building", "running"), "status resolves the recorded host")
    r = sh(*bare, "status", spill, cwd=proj, env=dict(os.environ, RJOB_STATE=str(TMP / "empty-state")))
    check(r.returncode == 0 and json.loads(r.stdout)["state"] in ("building", "running"),
          "job missing from the record is found on the project host that knows it")
    r = sh(*bare, "status", spill, cwd=TMP, check_rc=False,
           env={**{k: v for k, v in os.environ.items() if k != "RJOB_HOST"}, "RJOB_STATE": str(TMP / "empty-state")})
    check(r.returncode == 75 and "unreachable mac" in r.stderr, "no record, no project: falls back to mac as before")
    r = sh(*bare, "status", "20990101-000000-abcdef", check_rc=False, cwd=proj,
           env={k: v for k, v in os.environ.items() if k != "RJOB_HOST"})
    check(r.returncode == 75 and "no project host knows it (no answer from deadhost)" in r.stderr,
          "unknown job id asks for --host; exit 75 while a host is silent")
    r = rj("--project", str(cost), "status", "20990101-000000-abcdef", check_rc=False)
    check(r.returncode == 6 and "no project host knows it;" in r.stderr, f"job unknown to every project host: exit 6 ({r.returncode})")
    r = rj("status", "20990101-000000-abcdef", "--host", "gpux", check_rc=False)
    check(r.returncode == 6 and "no such job" in r.stderr, f"job unknown to its host: exit 6 ({r.returncode})")
    r = rj("--project", str(dead), "submit", str(spec("p-dead", "cpus = 1")), check_rc=False)
    check(r.returncode == 75, f"submit with every host down: exit 75 ({r.returncode})")
    r = rj("--project", str(dead), "submit", str(spec("p-dead", "cpus = 1")), "--dry-run", "--idempotency-key", "pd", check_rc=False)
    check(r.returncode == 75 and "is new" not in r.stderr, f"keyed dry run with every host down: exit 75 ({r.returncode})")
    r = rj(*cp, "submit", str(spec("p-3gpu-place", 'device = "cuda"\ngpus = 3')), "--dry-run", "--idempotency-key", "pg", check_rc=False)
    check(r.returncode == 2, f"keyed dry run no host can ever run: exit 2 ({r.returncode})")
    r = rj(*cp, "submit", str(spec("p-3gpu-place", 'device = "cuda"\ngpus = 3')), check_rc=False)
    check(r.returncode == 2, f"submit no host can ever run: exit 2 ({r.returncode})")
    r = rj("submit", str(spec("p-down", "cpus = 1")), "--host", "deadhost", check_rc=False)
    check(r.returncode == 75, f"submit to an unreachable host: exit 75 ({r.returncode})")
    broken = {"no run": 'name = "x"\n', "not toml": "[run\n", "bad cpus": '[resources]\ncpus = "many"\n[run]\nargv = ["true"]\n',
              "missing overlay": '[run]\nargv = ["true"]\nfiles = ["nope"]\n',
              "missing data": '[data]\n"a" = "nope.bin"\n[run]\nargv = ["true"]\n',
              "missing repo": '[code]\npath = "/nonexistent/repo"\n[run]\nargv = ["true"]\n'}
    for what, text in broken.items():
        for extra in ([], ["--dry-run"], ["--idempotency-key", "broken"]):
            r = rj("submit", str(write_spec(proj / "jobs/broken", text)), "--host", "deadhost", *extra, check_rc=False)
            check(r.returncode == 2 and "Traceback" not in r.stderr, f"broken spec ({what}) {extra}: exit 2 before any host is asked ({r.returncode})")
    r = rj("submit", str(proj / "nope.toml"), check_rc=False)
    check(r.returncode == 2 and "Traceback" not in r.stderr, "missing job.toml: exit 2")
    rec_runs = [json.loads(l) for l in (TMP / "state/jobs.jsonl").read_text().splitlines() if spill in l][0]
    check(rec_runs["host"] == "gpux" and rec_runs["job"]["runs_dir"] == str(proj / "runs"),
          "record keeps host; runs_dir defaults from project file")
    for j in (full, spill):
        rj("cancel", j)

    # GPU ids: two cuda jobs get disjoint GPUs, a third waits
    g = [rj("submit", str(spec(f"g{i}", 'device = "cuda"\ncpus = 1'))).stdout.strip() for i in range(3)]
    ids = [cvd(j) for j in g[:2]]
    check(sorted(ids) == ["0", "1"], f"concurrent cuda jobs get disjoint CUDA_VISIBLE_DEVICES {ids}")
    time.sleep(1)
    check(json.loads(rj("status", g[2]).stdout)["state"] == "queued", "third cuda job waits for a GPU")
    prov = json.loads(rj("provenance", g[0]).stdout)
    check(prov.get("gpu_ids") in ([0], [1]), "provenance records gpu ids")
    check("ORDER=PCI_BUS_ID" in rj("logs", g[0]).stdout, "CUDA jobs get CUDA_DEVICE_ORDER=PCI_BUS_ID")
    hosts = rj("hosts", cwd=proj).stdout
    check("gpux" in hosts and "0/2" in hosts and "deadhost\tunreachable" in hosts, "rjob hosts shows load and unreachable hosts")
    check(sum(l.startswith("gpux\t") for l in rj("--project", str(proj / "rjob.toml"), "list", "--all").stdout.splitlines()) == 4, "list --all prefixes hosts")
    rj("cancel", g[0])
    check(wait_state_any(rj, g[2], {"running"})["state"] == "running", "queued cuda job starts when a GPU frees")
    check(cvd(g[2]) == ids[0], "freed GPU id is reused")
    for j in g[1:]:
        rj("cancel", j)

    # memory estimates on gpux (10 GB)
    m = [rj("submit", str(spec(f"m{i}", "cpus = 1\nmem_gb = 6")), "--host", "gpux").stdout.strip() for i in range(2)]
    wait_state_any(rj, m[0], {"running"})
    time.sleep(1)
    check(json.loads(rj("status", m[1]).stdout)["state"] == "queued", "mem_gb blocks co-scheduling")
    for j in m:
        rj("cancel", j)
    big = rj("submit", str(spec("mbig", "cpus = 1\nmem_gb = 64")), "--host", "gpux").stdout.strip()
    check(wait_state_any(rj, big, {"running"})["state"] == "running", "oversize mem job runs alone")
    rj("cancel", big)

    # compat: no project file, no --host -> $RJOB_HOST (else mac)
    lone = write_spec(TMP / "lone", 'name = "lone"\n[run]\nargv = ["python", "x.py"]\n')
    r = sh(*bare, "submit", str(lone), "--dry-run", env=dict(os.environ, RJOB_HOST="testhost"))
    check(host_of(r) == "testhost", "no project: $RJOB_HOST as before")
    r = sh(*bare, "submit", str(lone), "--dry-run", env={k: v for k, v in os.environ.items() if k != "RJOB_HOST"})
    check(host_of(r) == "mac", "no project, no $RJOB_HOST: mac as before")
    r = rj("--project", str(proj), "submit", str(lone), "--dry-run")
    check(host_of(r) == "macx", "--project applies to a spec outside the project dir")

    # a real pre-multi-host runner: `info brief` falls back to full info
    old = sh("git", "-C", str(REPO), "show", f"{OLD_RUNNER_REV}:host/run_job.py").stdout
    setup_host(TMP / "home-oldhost", "", runner=old)
    oi = rec.host_info("oldhost")
    check(oi is not None and "default_python" in oi and "free" not in oi, "old runner: info brief falls back to full info")
    bi = rec.host_info("gpux")
    check(bi is not None and "devices" in bi and "default_python" not in bi and "idle" in bi, "new runner: brief info")
    pj = proj / "old.toml"
    pj.write_text('[[hosts]]\nalias = "oldhost"\n[[hosts]]\nalias = "deadhost"\n')
    r = rj("--project", str(pj), "submit", str(spec("p-old", "cpus = 1")), "--dry-run")
    check(host_of(r) == "oldhost", "placement uses an idle old runner")

    # oversize memory on an idle host fits, whatever the rounding
    idle = {"free": {"gpu": 0, "cpu": 4, "mem_gb": 13.25}, "slots": {"gpu": 0, "cpu": 4, "mem_gb": 13.25},
            "idle": True, "queue_len": 0}
    check(rec.fits_now(idle, {"cpus": 1, "mem_gb": 20}) is True, "oversize mem job fits an idle host")
    check(rec.fits_now(dict(idle, idle=False), {"cpus": 1, "mem_gb": 20}) is False, "oversize mem job waits on a busy host")

    # installer resource detection, with a BSD-style seq that would add a trailing separator
    stub = TMP / "stub"
    stub.mkdir()
    for name, body in {"uname": '[[ "$1" == -m ]] && echo x86_64 || echo Linux',
                       "nvidia-smi": 'echo "GPU 0: A"; echo "GPU 1: B"',
                       "seq": 'echo "0, 1, "'}.items():
        (stub / name).write_text("#!/bin/bash\n" + body + "\n")
        (stub / name).chmod(0o755)
    env = dict(os.environ, PATH=f"{stub}:/usr/bin:/bin", HOME=str(TMP / "nohome"))
    r = sh("bash", str(REPO / "host/install.sh"), "--print-config", env=env, check_rc=False)
    check(r.returncode == 0 and "gpu_ids = [0, 1]" in r.stdout and not (TMP / "nohome").exists(),
          "install.sh --print-config detects GPUs and installs nothing")
    r = sh("bash", str(REPO / "host/install.sh"), "--print-config", env=dict(env, RJOB_GPU_IDS="0;x"), check_rc=False)
    check(r.returncode != 0 and "bad resources" in r.stderr, "install.sh rejects a malformed override")

    # placement against a runner that predates multi-host (no devices/free in info)
    rec.host_info = lambda h: {"default_python": {"mps": h == "old", "cuda": False}, "running": [],
                               "queued": [], "slots": {"gpu": 1, "cpu": 2}}
    pr = {"hosts": [{"alias": "busy"}, {"alias": "old"}]}
    check(rec.place(pr, {"device": "mps"})[0] == "old", "old-style info: device from default_python")
    check(rec.place(pr, {"device": "cpu"})[0] == "busy", "old-style info: idle host is used")


def autostop():
    """Server autostop: host/power/rjob-autostop with the fake provider against a test host `pw`."""
    import getpass
    import signal
    home = TMP / "home-pw"
    setup_host(home, "cpu_slots = 2\nmem_gb = 10\n")
    os.environ["RJOB_AUTOSTOP_STATUS"] = str(TMP / "pw-status.json")
    r = sh(os.environ["RJOB_SSH"], "pw", "request-stop", check_rc=False)
    check(r.returncode == 2 and "no autostop" in r.stderr, "request-stop refused on a host without autostop")
    os.environ["RJOB_AUTOSTOP_BIN"] = str(REPO / "host/power/rjob-autostop")
    fake_state = TMP / "pw-fake.json"
    cfg = TMP / "autostop.toml"

    def write_cfg(logins='["true"]', fail="false"):
        cfg.write_text(f'worker = "{getpass.getuser()}"\nrunner_python = "{sys.executable}"\n'
                       f'runner = "{home}/rjob/bin/run_job.py"\nrjob_root = "{home}/rjob"\n'
                       f'idle_minutes = 0.05\nlogins_cmd = {logins}\nprovider = "fake"\n'
                       f'[fake]\nstate_file = "{fake_state}"\nfail = {fail}\n')
    write_cfg()
    bare = [sys.executable, str(REPO / "client/rjob"), "--host", "pw"]

    def rj(*args, check_rc=True):
        return sh(*bare, *args, check_rc=check_rc)

    def wd(*args):
        r = sh(sys.executable, str(REPO / "host/power/rjob-autostop"), *args, check_rc=False,
               env=dict(os.environ, RJOB_AUTOSTOP_CONFIG=str(cfg)))
        return r.returncode, json.loads(r.stdout) if r.stdout.strip().startswith("{") else {"raw": r.stdout + r.stderr}

    def runner(*args):
        return sh(sys.executable, str(home / "rjob/bin/run_job.py"), *args,
                  env=dict(os.environ, RJOB_ROOT=str(home / "rjob")))

    def verb(cmd, check_rc=True):  # runner verbs without a client command yet (rjob power: phase 2)
        return sh(os.environ["RJOB_SSH"], "pw", cmd, check_rc=check_rc)

    def calls():
        return json.loads(fake_state.read_text())["calls"] if fake_state.exists() else []

    def boot():
        runner("_power-boot")
        st = json.loads(fake_state.read_text()) if fake_state.exists() else {"calls": []}
        fake_state.write_text(json.dumps({**st, "state": "RUNNING"}))

    stopping = home / "rjob/power/stopping"
    idle = lambda: time.sleep(3.3)  # past idle_minutes = 0.05
    sleeper = "import os, time\nos.makedirs('outputs', exist_ok=True)\ntime.sleep(float(open('t').read()))\n"

    def job(name, t, res="cpus = 1"):
        spec = write_spec(TMP / "pwjobs" / name, f'name = "{name}"\n[resources]\n{res}\n[run]\n'
                          'argv = ["python", "main.py"]\nfiles = ["main.py", "t"]\n', {"main.py": sleeper, "t": str(t)})
        return rj("submit", str(spec), check_rc=False)

    j = job("as-busy", 4).stdout.strip()
    wait_state_any(rj, j, {"running"})
    rc, st = wd()
    check(st.get("decision", "").startswith("wait: busy") and not calls(), f"autostop waits while a job runs ({st.get('decision')})")
    wait_state_any(rj, j, {"done"})
    rc, st = wd()
    check(st.get("decision", "").startswith("wait: idle") and not calls(), "autostop waits for the idle window after a job")
    idle()
    rj("info")
    rj("status", j)
    rj("list")
    rc, st = wd()
    check(rc == 0 and st.get("decision", "").startswith("stop sent") and calls() == ["stop"],
          f"idle host stops through the provider; info/status/list are not activity ({st.get('decision')})")
    check(stopping.exists(), "stopping marker set before the stop")
    r = job("as-late", 0)
    check(r.returncode != 0 and "host is stopping" in r.stderr, "submit refused while the host is stopping")
    pw = json.loads(rj("info").stdout)["power"]
    check(pw["stopping"] and pw["autostop"]["decision"].startswith("stop sent"), "info reports the power state and last decision")
    idle()  # the refused submit was runner activity
    rc, st = wd()
    check(st.get("decision") == "no action: instance is STOPPED" and calls() == ["stop"], "no second stop for a stopped instance")
    boot()
    check(not stopping.exists(), "boot clears the stopping marker")

    check(verb("hold 1").returncode == 0, "hold accepted")
    idle()
    rc, st = wd()
    check(st.get("decision", "").startswith("wait: hold") and calls() == ["stop"], "hold keeps an idle host up")
    check(verb("hold 13", check_rc=False).returncode != 0, "hold over 12 h rejected")
    check(verb("hold 1;id", check_rc=False).returncode != 0, "malformed hold rejected")
    verb("request-stop")
    rc, st = wd()
    check(st.get("decision") == "stop sent: stop requested" and calls() == ["stop", "stop"], "request-stop overrides a hold")
    boot()
    verb("hold 0")
    check(not (home / "rjob/power/stop_requested").exists(), "boot clears the stop request")

    idle()
    rj("logs", j)
    rc, st = wd()
    check(st.get("decision", "").startswith("wait: idle"), "a runner command restarts the idle clock")

    write_cfg(logins='["echo", "someone pts/0"]')
    idle()
    rc, st = wd()
    check(st.get("decision", "").startswith("wait: 1 interactive login") and not stopping.exists(),
          "no stop while someone is logged in")
    write_cfg(fail="true")
    rc, st = wd()
    check(rc == 1 and st.get("error") and st.get("decision") == "error: host stays up" and not stopping.exists(),
          "provider failure: host stays up and accepts jobs")
    write_cfg()
    rc, st = wd("--dry-run")
    check(st.get("decision", "").startswith("would stop") and calls() == ["stop", "stop"] and not stopping.exists(),
          "dry run decides but never stops")

    j = job("as-drain", 3).stdout.strip()
    wait_state_any(rj, j, {"running"})
    verb("request-stop")
    rc, st = wd()
    check(st.get("decision", "").startswith("wait: busy") and calls() == ["stop", "stop"], "request-stop never stops a busy host")
    wait_state_any(rj, j, {"done"})
    rc, st = wd()
    check(st.get("decision") == "stop sent: stop requested", "requested stop happens once the host is idle, without the idle window")
    boot()

    # jobs queued when the host went down (raw stop) start at boot
    a = job("as-a", 60, "cpus = 1\nmem_gb = 6").stdout.strip()
    wait_state_any(rj, a, {"running"})
    b = job("as-b", 0, "cpus = 1\nmem_gb = 6").stdout.strip()
    check(json.loads(rj("status", b).stdout)["state"] == "queued", "second job queued behind the memory budget")
    sa = json.loads(rj("status", a).stdout)
    for pid in (sa.get("child_pgid"), sa.get("pid")):
        if pid:
            try:
                os.killpg(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
    time.sleep(0.5)
    check(json.loads(rj("status", a).stdout)["state"] == "dead", "killed job shows dead, like a raw stop")
    time.sleep(1)
    check(json.loads(rj("status", b).stdout)["state"] == "queued", "nothing starts the queued job before boot")
    runner("_power-boot")
    check(wait_state_any(rj, b, {"done"})["state"] == "done", "boot unit starts jobs queued before the stop")

    # nebius provider: CLI calls and their arguments, with a stub `nebius`
    stub = TMP / "nebius-stub"
    log = TMP / "nebius-argv.log"
    stub.write_text(f'#!/bin/bash\necho "$*" >> {log}\n[[ "$3" == get ]] && echo \'"running"\'\nexit 0\n')
    stub.chmod(0o755)
    sys.path.insert(0, str(REPO / "host/power"))
    from providers import ProviderError, nebius
    ncfg = {"cli": str(stub), "instance_id": "computeinstance-e00abc", "profile": "rjob-autostop"}
    check(nebius.state(ncfg) == "RUNNING", "nebius provider reads .status.state, unquoted and upper-cased")
    nebius.stop(ncfg)
    nebius.start(ncfg)
    lines = log.read_text().splitlines()
    check(lines[0].startswith("compute instance get --format jsonpath={.status.state} --id computeinstance-e00abc")
          and all("--profile rjob-autostop" in l for l in lines), f"nebius get/profile arguments {lines[0]}")
    check(lines[1].startswith("compute instance stop --async") and lines[2].startswith("compute instance start --async"),
          "nebius stop and start are asynchronous")
    for badcfg in ({**ncfg, "instance_id": "x; rm -rf /"}, {**ncfg, "profile": "--debug"}, {**ncfg, "cli": "/nonexistent"}):
        try:
            nebius.state(badcfg)
            ok = False
        except ProviderError:
            ok = True
        check(ok, f"nebius provider rejects {sorted(set(badcfg.items()) - set(ncfg.items()))}")

    env = dict(os.environ, HOME=str(home))
    bad = [c for c in ("_power-check 1 1", "_power-abort", "_power-boot", "hold", "request-stop now")
           if subprocess.run([str(home / "rjob/bin/run-job")], env=dict(env, SSH_ORIGINAL_COMMAND=c),
                             capture_output=True, text=True).returncode != 2]
    check(not bad, f"internal power verbs and bad arguments rejected over ssh {bad}")


def rjob_power():
    """rjob power status|start|stop|hold against the autostop test host `pw` and the fake provider."""
    import getpass
    home = TMP / "home-pw"
    fake_state = TMP / "pw-fake.json"
    down = home / "DOWN"
    fake_state.write_text(json.dumps({"state": "RUNNING", "calls": []}))
    cfg = TMP / "autostop-power.toml"
    cfg.write_text(f'worker = "{getpass.getuser()}"\nrunner_python = "{sys.executable}"\n'
                   f'runner = "{home}/rjob/bin/run_job.py"\nrjob_root = "{home}/rjob"\n'
                   f'idle_minutes = 30\nlogins_cmd = ["true"]\nprovider = "fake"\n'
                   f'[fake]\nstate_file = "{fake_state}"\ndown_marker = "{down}"\n')
    pconf = TMP / "power.toml"
    pconf.write_text(f'[hosts.pw]\nprovider = "fake"\n[hosts.pw.fake]\nstate_file = "{fake_state}"\ndown_marker = "{down}"\n')
    proj = TMP / "pwproj"
    proj.mkdir()
    (proj / "rjob.toml").write_text('[[hosts]]\nalias = "pw"\ncost_per_hour = 0.55\n')
    env = dict(os.environ, RJOB_POWER_CONFIG=str(pconf))
    bare = [sys.executable, str(REPO / "client/rjob"), "--project", str(proj)]

    def rp(*args, check_rc=False):
        return sh(*bare, "power", *args, env=env, check_rc=check_rc)

    def wd():
        return sh(sys.executable, str(REPO / "host/power/rjob-autostop"), check_rc=False,
                  env=dict(os.environ, RJOB_AUTOSTOP_CONFIG=str(cfg)))

    def calls():
        return json.loads(fake_state.read_text())["calls"]

    def row():
        out = rp("status", "pw").stdout.splitlines()
        return out[1].split("\t") if len(out) > 1 else []

    pconf.chmod(0o644)
    r = rp("status")
    check(r.returncode != 0 and "chmod 600" in r.stderr, "power.toml readable by others is refused")
    pconf.chmod(0o600)
    rw = row()
    check(rw[:4] == ["pw", "RUNNING", "0.55", "0/0"], f"power status: cloud state, cost, jobs {rw}")
    r = rp("hold", "pw", "1")
    check(r.returncode == 0 and "hold until" in r.stdout and row()[5] != "-", "power hold sets a hold shown in status")
    rp("hold", "pw", "0", check_rc=True)
    r = rp("stop", "pw")
    check(r.returncode == 0 and "stop requested" in r.stdout and row()[7] == "yes", "power stop asks the host (request-stop)")
    check(calls() == [], "the client never calls the provider's stop")
    wd()
    check(calls() == ["stop"] and down.exists(), "the host's watchdog does the stop")
    jid = [json.loads(l)["id"] for l in (TMP / "state/jobs.jsonl").read_text().splitlines()
           if json.loads(l)["host"] == "pw"][-1]
    r = sh(*bare, "status", jid, env=env, check_rc=False)
    check(r.returncode == 4 and "is a cloud host, now STOPPED: rjob power start pw" in r.stderr,
          "a command on a stopped cloud host says how to start it")
    rw = row()
    check(rw[1:4] == ["STOPPED", "0.55", "-"], f"power status of a stopped host {rw}")
    r = sh(*bare, "hosts", env=env, check_rc=False)
    check("pw\tstopped (rjob power start pw)" in r.stdout, f"rjob hosts shows a stopped cloud host as stopped {r.stdout!r}")
    r = rp("start", "pw", "--timeout", "2")
    check(r.returncode != 0 and "still marks it stopping" in r.stderr,
          "power start waits until the boot unit cleared the stopping marker")
    st = json.loads(fake_state.read_text())
    fake_state.write_text(json.dumps({**st, "state": "STOPPED"}))
    (home / "rjob/power/stopping").unlink()
    r = rp("start", "pw")
    check(r.returncode == 0 and "starting pw (0.55/h)" in r.stderr and "pw is up" in r.stderr and not down.exists(),
          f"power start starts and waits for the runner {r.stderr[-200:]}")
    sh(sys.executable, str(home / "rjob/bin/run_job.py"), "_power-boot", env=dict(os.environ, RJOB_ROOT=str(home / "rjob")))
    r = rp("start", "pw")
    check(r.returncode == 0 and calls() == ["stop", "start", "start"] and "starting" not in r.stderr,
          "power start on a running host does nothing")
    r = rp("start", "nohost")
    check(r.returncode != 0 and "not in" in r.stderr, "power start only for hosts in power.toml")
    st = json.loads(fake_state.read_text())
    fake_state.write_text(json.dumps({**st, "state": "STOPPED"}))
    r = rp("start", "pw", "--no-wait")
    check(r.returncode == 0 and calls()[-1] == "start" and "is up" not in r.stderr, "power start --no-wait")
    pconf.write_text(pconf.read_text() + "fail = true\n")
    r = rp("status", "pw")
    check(r.returncode == 0 and "error: fake provider failure" in r.stdout, "status reports a provider error")
    down.touch()
    for cmd in ("status", "fetch"):
        r = sh(*bare, cmd, jid, env=env, check_rc=False)
        check(r.returncode == 5, f"{cmd}: unreadable cloud state: exit 5 ({r.returncode})")
    down.unlink()
    r = rp("start", "pw")
    check(r.returncode == 5, f"power start, unreadable cloud state: exit 5 ({r.returncode})")
    pconf.write_text(f'[hosts.pw]\nprovider = "../etc"\n')
    r = rp("start", "pw")
    check(r.returncode != 0 and "must name a module" in r.stderr, "provider names are plain module names")
    down.touch()
    r = sh(*bare, "status", jid, env=env, check_rc=False)
    check(r.returncode == 75 and "unreachable pw" in r.stderr and "must name a module" not in r.stderr,
          "a broken power.toml does not hide the ssh error")
    down.unlink()


def start_on_submit():
    """Part 3: placement counts a stopped on-demand host, and submit / fetch --start start it.
    Hosts: odmac (free, max_hours 2) and odcloud (on-demand, fake provider, boot hook)."""
    import hashlib
    import io
    import re
    import tarfile
    import threading
    mac, home = TMP / "home-odmac", TMP / "home-odcloud"
    status = TMP / "od-status.json"   # the watchdog's last word, from before this boot
    status.write_text(json.dumps({"checked": "2026-01-01T00:00:00+0000", "decision": "stop sent"}))
    os.environ["RJOB_AUTOSTOP_STATUS"] = str(status)
    setup_host(mac, "cpu_slots = 2\n")
    setup_host(home, "cpu_slots = 2\n")
    fake_state, down, marker = TMP / "od-fake.json", home / "DOWN", home / "rjob/power/stopping"
    fake_state.write_text(json.dumps({"state": "STOPPED", "calls": []}))
    down.touch()
    boot = ["env", f"RJOB_ROOT={home}/rjob", sys.executable, str(home / "rjob/bin/run_job.py"), "_power-boot"]
    pconf = TMP / "od-power.toml"
    pconf.write_text(f'[hosts.odcloud]\nprovider = "fake"\n[hosts.odcloud.fake]\nstate_file = "{fake_state}"\n'
                     f'down_marker = "{down}"\non_start = {json.dumps(boot)}\n')
    pconf.chmod(0o600)
    proj = TMP / "odproj"
    proj.mkdir()
    (proj / "rjob.toml").write_text('runs_dir = "runs"\n[[hosts]]\nalias = "odmac"\nmax_hours = 2\n'
                                    '[[hosts]]\nalias = "odcloud"\ndevices = ["cpu"]\ncost_per_hour = 0.55\n'
                                    'power = "on-demand"\n')
    env = dict(os.environ, RJOB_POWER_CONFIG=str(pconf), RJOB_POWER_POLL="0.3")
    bare = [sys.executable, str(REPO / "client/rjob"), "--project", str(proj)]

    def rj(*args, check_rc=False):
        return sh(*bare, *args, env=env, check_rc=check_rc)

    def spec(name, hours, extra=""):
        return str(write_spec(proj / "jobs" / name, f'name = "{name}"\n{extra}[resources]\ncpus = 1\n'
                              f'timeout_hours = {hours}\n[run]\nargv = ["python", "main.py"]\nfiles = ["main.py"]\n',
                              {"main.py": "import os\nos.makedirs('outputs', exist_ok=True)\n"
                                          "open('outputs/r.txt', 'w').write('ok')\n"}))

    def calls():
        return json.loads(fake_state.read_text())["calls"]

    def cloud_stop():  # what autostop's provider call does
        st = json.loads(fake_state.read_text())
        fake_state.write_text(json.dumps({**st, "state": "STOPPED"}))
        down.touch()

    host_of = lambda r: r.stderr.split("host: ", 1)[-1].split(" ", 1)[0]
    r = rj("submit", spec("od-short", 1), "--dry-run")
    check(host_of(r) == "odmac" and calls() == [], f"short job goes to the free host; nothing started {r.stderr!r}")
    r = rj("submit", spec("od-long", 3), "--dry-run")
    check(host_of(r) == "odcloud" and "stopped; no running host has room now, starting it" in r.stderr
          and "dry run: submit would start odcloud" in r.stderr and calls() == [],
          f"long job placed on the stopped on-demand host; dry run starts nothing {r.stderr!r}")
    r = rj("submit", spec("od-long", 3), "--dry-run", "--no-start")
    check(host_of(r) == "odmac" and "odcloud: stopped (--no-start)" in r.stderr, "--no-start passes over a stopped host")
    r = rj("submit", spec("od-long", 3))
    jid = r.stdout.strip()
    check(r.returncode == 0 and "starting odcloud (0.55/h)" in r.stderr and calls() == ["start"] and not down.exists(),
          f"submit starts the stopped host, then queues the job {r.stderr[-300:]!r}")
    check(wait_state_any(lambda *a: rj(*a, check_rc=True), jid, {"done"})["state"] == "done", "the job runs on the started host")
    rows = [l.split("\t") for l in rj("power", "status", "odcloud").stdout.splitlines()[1:]]
    check(rows and rows[0][4].startswith("no check since boot"), f"a watchdog decision from before the boot is shown as stale {rows}")
    r = rj("submit", spec("od-long2", 3))
    check(r.returncode == 0 and calls() == ["start"] and "starting" not in r.stderr, "a running on-demand host is used as is")
    cloud_stop()
    r = rj("status", jid)
    check(r.returncode == 4 and "now STOPPED: rjob power start odcloud" in r.stderr and calls() == ["start"],
          "status on a stopped host names the state and starts nothing")
    r = rj("fetch", jid)
    check(r.returncode == 4 and calls() == ["start"], "fetch without --start starts nothing, exit 4")
    fake_state.write_text(json.dumps({**json.loads(fake_state.read_text()), "state": "STOPPING"}))
    r = rj("status", jid)
    check(r.returncode == 4 and "now STOPPING" in r.stderr, "status on a stopping host: exit 4")
    cloud_stop()
    r = rj("fetch", jid, "--start")
    check(r.returncode == 0 and calls() == ["start", "start"] and (proj / "runs" / jid / "outputs/r.txt").read_text() == "ok",
          f"fetch --start starts the host and fetches {r.stderr[-300:]!r}")
    cloud_stop()
    r = rj("--host", "odcloud", "submit", spec("od-pin-ns", 1), "--no-start")
    check(r.returncode == 75 and calls() == ["start", "start"], "a pinned stopped host with --no-start is not started, exit 75")
    r = rj("--host", "odcloud", "submit", spec("od-pin", 1), "--dry-run", "--idempotency-key", "od-dry")
    check(r.returncode == 0 and "was not checked" in r.stderr and calls() == ["start", "start"],
          f"keyed dry run on a stopped on-demand host passes with a note {r.stderr[-300:]!r}")
    r = rj("--host", "odcloud", "submit", spec("od-pin", 1))
    check(r.returncode == 0 and calls()[-1] == "start" and len(calls()) == 3, "a pinned stopped on-demand host is started")
    # autostop has set its marker and is about to stop the host: wait for the stop, start, submit
    marker.write_text("now\n")
    threading.Timer(1.5, cloud_stop).start()
    r = rj("submit", spec("od-race", 3))
    check(r.returncode == 0 and "is stopping; starting it again" in r.stderr and calls()[-1] == "start" and len(calls()) == 4
          and not marker.exists(), f"a stopping host is started again once stopped, then gets the job {r.stderr[-300:]!r}")
    # a marker from before this boot (the boot unit has not run yet) does not count as stopping
    marker.write_text("old\n")
    os.utime(marker, (1, 1))
    r = rj("submit", spec("od-stale", 3))
    check(r.returncode == 0 and len(calls()) == 4 and marker.exists(), "a stale stopping marker neither blocks nor delays a submit")
    marker.unlink()
    # the marker appears between the check and the submit: refused, started again, resubmitted once
    cl = load_client()
    cl.POWER_CONFIG = pconf
    started = []
    cl.power_start = lambda *a: (started.append(a[0]), marker.unlink())
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        raw = json.dumps({"name": "od-retry", "resources": {}, "run": {"argv": ["true"], "files": []},
                          "runs_dir": str(proj / "runs")}).encode()
        ti = tarfile.TarInfo("job.json")
        ti.size = len(raw)
        tar.addfile(ti, io.BytesIO(raw))
    marker.write_text("now\n")
    jr = cl.submit_payload("odcloud", buf.getvalue(), True, 0.55)
    check(started == ["odcloud"] and re.match(r"^\d{8}-\d{6}-[0-9a-f]{6}$", jr), f"a 'host is stopping' refusal is retried once ({jr})")
    marker.write_text("now\n")
    try:
        cl.submit_payload("odcloud", buf.getvalue(), False, 0.55)
        check(False, "an unmanaged host's refusal is not retried")
    except SystemExit as exc:
        check(started == ["odcloud"] and exc.code == 75, "an unmanaged host's refusal is not retried")
    marker.unlink()
    # --strict-key: a stopped on-demand host is started and asked, never a reason to refuse
    keys = TMP / "state/keys"
    jobs_dir = home / "rjob/jobs"
    n = len(calls())
    r = rj("submit", spec("od-strict-cloud", 3), "--idempotency-key", "st-1")
    sid = r.stdout.strip()
    check(r.returncode == 0 and host_of(r) == "odcloud", f"keyed job on the cloud host {r.stderr[-200:]!r}")
    wait_state_any(lambda *a: rj(*a, check_rc=True), sid, {"done"})
    cloud_stop()
    shutil.rmtree(keys)
    r = rj("submit", spec("od-short", 1), "--idempotency-key", "st-2", "--strict-key", "--dry-run")
    check(r.returncode == 0 and "would start odcloud to ask it" in r.stderr and "is new" not in r.stderr
          and "odcloud was not asked" in r.stderr and len(calls()) == n, "strict dry run starts nothing and does not call the key new")
    r = rj("submit", spec("od-long", 3), "--idempotency-key", "st-2", "--strict-key", "--dry-run")
    check(r.returncode == 0 and host_of(r) == "odcloud" and "is new" not in r.stderr and "odcloud was not asked" in r.stderr,
          f"nor when the stopped host is the chosen one {r.stderr[-300:]!r}")
    keys.mkdir(parents=True, exist_ok=True)
    pin = keys / (hashlib.sha256(b"st-pin").hexdigest() + ".json")
    pin.write_text(json.dumps({"key": "st-pin", "fingerprint": "", "host": "odcloud", "id": None}))
    r = rj("submit", spec("od-long", 3), "--idempotency-key", "st-pin", "--dry-run")
    check(r.returncode == 0 and "was not checked" in r.stderr and "is new" not in r.stderr and len(calls()) == n
          and json.loads(pin.read_text())["id"] is None, f"dry run, pin without id, host off: not called new {r.stderr[-300:]!r}")
    pin.unlink()
    r = rj("submit", spec("od-short", 1), "--idempotency-key", "st-2", "--strict-key", "--no-start")
    check(r.returncode == 75 and len(calls()) == n and r.stdout == "", "strict with --no-start and a stopped host: exit 75")
    r = rj("submit", spec("od-short", 1), "--idempotency-key", "st-2", "--strict-key")
    check(r.returncode == 0 and host_of(r) == "odmac" and len(calls()) == n + 1,
          f"strict: the stopped host is started and asked, then the job goes to the free host {r.stderr[-300:]!r}")
    cloud_stop()
    shutil.rmtree(keys, ignore_errors=True)
    before = sorted(p.name for p in jobs_dir.iterdir())
    r = rj("submit", spec("od-strict-cloud", 3), "--idempotency-key", "st-1", "--strict-key")
    check(r.returncode == 0 and r.stdout.strip() == sid and sorted(p.name for p in jobs_dir.iterdir()) == before,
          f"strict: a lost pin's job is found on the stopped chosen host {r.stderr[-300:]!r}")
    # the cloud host has the key, but placement (its hours no longer matter) would pick the free host
    cloud_stop()
    shutil.rmtree(keys, ignore_errors=True)
    ptext = (proj / "rjob.toml").read_text()
    (proj / "rjob.toml").write_text(ptext.replace("max_hours = 2\n", ""))
    r = rj("submit", spec("od-strict-cloud", 3), "--idempotency-key", "st-1", "--strict-key")
    check(r.returncode == 0 and r.stdout.strip() == sid, f"strict: found on a stopped host placement did not choose {r.stderr[-300:]!r}")
    (proj / "rjob.toml").write_text(ptext + '[[hosts]]\nalias = "deadhost"\n')
    cloud_stop()
    n = len(calls())
    r = rj("submit", spec("od-short", 1), "--idempotency-key", "st-3", "--strict-key")
    check(r.returncode == 75 and "deadhost" in r.stderr and len(calls()) == n, "strict: an unreachable host refuses before any start, exit 75")
    r = rj("submit", spec("od-short", 1), "--strict-key")
    check(r.returncode == 2, "--strict-key without a key: exit 2")
    (proj / "rjob.toml").write_text(ptext)
    for bad in ('power = "always"\ndevices = ["cpu"]', 'power = "on-demand"'):
        (proj / "bad.toml").write_text(f'[[hosts]]\nalias = "x"\n{bad}\n')
        r = sh(sys.executable, str(REPO / "client/rjob"), "--project", str(proj / "bad.toml"), "hosts", check_rc=False)
        check(r.returncode != 0 and "on-demand" in r.stderr, f"rjob.toml power field validated: {bad!r}")


def nebius_setup_scripts():
    """host/power/nebius-grant-power.sh (laptop) and nebius-setup-profile.sh (VM) against a stub CLI."""
    import getpass
    d = TMP / "nb"
    (d / "bin").mkdir(parents=True)
    st = d / "state"
    st.mkdir()
    log = d / "argv.log"
    stub = d / "bin/nebius"
    stub.write_text(f"""#!/bin/bash
echo "$*" >> {log}
S={st}
arg() {{ local k="$1"; shift; while [ $# -gt 0 ]; do [ "$1" = "$k" ] && {{ echo "$2"; return; }}; shift; done; }}
once() {{ if [ -e "$S/$1" ]; then echo "ALREADY_EXISTS: $1" >&2; exit 1; fi; touch "$S/$1"; }}
case "$1 $2 $3" in
  "compute instance get-by-name") echo computeinstance-e00test ;;
  "compute instance get") case "$*" in *metadata.name*) echo '"testvm"' ;; *) echo '"'"${{STUB_STATE:-RUNNING}}"'"' ;; esac ;;
  "iam service-account get-by-name") [ -e "$S/sa" ] && echo serviceaccount-e00sa || exit 1 ;;
  "iam service-account create") touch "$S/sa"; echo serviceaccount-e00sa ;;
  "iam service-account list") exit "${{STUB_IAM_RC:-1}}" ;;
  "iam group get-by-name") [ -e "$S/group" ] && echo group-e00grp || exit 1 ;;
  "iam group create") touch "$S/group"; echo group-e00grp ;;
  "iam group-membership create") once member ;;
  "iam access-permit create") once permit ;;
  "iam auth-public-key generate") echo '{{"subject-credentials": "secret"}}' > "$(arg --output "$@")" ;;
  *) case "$1 $2" in
       "profile list") cat "$S/profiles" 2>/dev/null ;;
       "profile create") arg --profile "$@" >> "$S/profiles" ;;
       *) echo "stub: unexpected $*" >&2; exit 3 ;;
     esac ;;
esac
""")
    stub.chmod(0o755)
    env = dict(os.environ, PATH=f"{d / 'bin'}:{os.environ['PATH']}")
    out = d / "out"
    out.mkdir()
    grant = ["bash", str(REPO / "host/power/nebius-grant-power.sh"), "--tenant-id", "tenant-e00t",
             "--project-id", "project-e00p", "--instance-name", "TestVM_1", "--out", str(out)]

    r = sh(*grant, "--expires-at", "2027-10-22T00:00:00Z", env=env, check_rc=False)
    lines = log.read_text().splitlines()
    cred = out / "rjob-autostop-testvm-1.json"
    check(r.returncode == 0 and cred.exists() and oct(cred.stat().st_mode & 0o777) == "0o600",
          f"grant script writes a mode-600 credentials file {r.stderr[-200:]}")
    check(any(l.startswith("iam access-permit create --parent-id group-e00grp --resource-id computeinstance-e00test "
                           "--role compute.instance-power-operator") for l in lines),
          "permit: power-operator, granted to the group, on the instance (not the project)")
    check(any("iam service-account create --parent-id project-e00p --name rjob-autostop-testvm-1" in l for l in lines)
          and any("iam group create --parent-id tenant-e00t --name rjob-power-testvm-1" in l for l in lines),
          "account in the project, group in the tenant, names from the instance")
    check(any("--expires-at 2027-10-22T00:00:00Z" in l for l in lines), "key expiry passed through")
    check("nebius-setup-profile.sh" in r.stdout and "--instance-id computeinstance-e00test" in r.stdout,
          "grant script prints the VM step with the ids filled in")
    r = sh(*grant, env=env, check_rc=False)
    check(r.returncode != 0 and "exists" in r.stderr, "grant script never overwrites a credentials file")
    cred.rename(d / "moved.json")
    n_create = sum("service-account create" in l for l in log.read_text().splitlines())
    r = sh(*grant, env=env, check_rc=False)
    check(r.returncode == 0 and n_create == sum("service-account create" in l for l in log.read_text().splitlines())
          and r.stdout.count("already exists") == 2, "re-run reuses account, group, membership and permit")
    r = sh("bash", str(REPO / "host/power/nebius-grant-power.sh"), "--tenant-id", "-x", "--project-id", "p",
           "--instance-id", "i", env=env, check_rc=False)
    check(r.returncode != 0 and "bad --tenant-id" in r.stderr, "grant script rejects ids that look like flags")

    etc = d / "etc"
    src = d / "tmp-cred.json"
    src.write_text('{"subject-credentials": "secret"}')
    setup = ["bash", str(REPO / "host/power/nebius-setup-profile.sh"), "--credentials", str(src),
             "--project-id", "project-e00p", "--instance-id", "computeinstance-e00test",
             "--worker", getpass.getuser(), "--cli", str(stub)]
    senv = dict(env, RJOB_POWER_ETC=str(etc))
    r = sh(*setup, env=senv, check_rc=False)
    dest = etc / "tmp-cred.json"
    cfgtext = (etc / "autostop.toml").read_text() if (etc / "autostop.toml").exists() else ""
    check(r.returncode == 0 and dest.exists() and not src.exists() and oct(dest.stat().st_mode & 0o777) == "0o600"
          and oct(etc.stat().st_mode & 0o777) == "0o700", f"setup script moves the key into a 700 dir, mode 600 {r.stderr[-300:]}")
    check('instance_id = "computeinstance-e00test"' in cfgtext and 'profile = "rjob-autostop"' in cfgtext
          and f'cli = "{stub}"' in cfgtext and f'worker = "{getpass.getuser()}"' in cfgtext and "REPLACE-ME" not in cfgtext,
          "setup script fills in autostop.toml")
    check(any(l.startswith("profile create --endpoint api.nebius.cloud --service-account-file " + str(dest))
              for l in log.read_text().splitlines()), "profile authenticates with the moved key")
    src.write_text("{}")
    r = sh(*setup, env=senv, check_rc=False)
    check(r.returncode == 0 and "exists; left as is" in r.stdout and "already filled in; kept" in r.stdout,
          "setup re-run keeps the profile and a filled-in config")
    src.write_text("{}")
    r = sh(*setup, env=dict(senv, STUB_IAM_RC="0"), check_rc=False)
    check(r.returncode != 0 and "broader" in r.stderr, "setup refuses a credential that can do more than power operations")
    src.write_text("{}")
    r = sh(*setup, env=dict(senv, STUB_STATE="STOPPED"), check_rc=False)
    check(r.returncode != 0 and "expected RUNNING" in r.stderr, "setup refuses when the VM state is not RUNNING")

    # the agents' VM: grant --for vm, then vm/nebius-vm-setup.sh, then rjob power status through the nebius provider
    for f in ("sa", "group", "member", "permit"):
        (st / f).unlink(missing_ok=True)
    vgrant = ["bash", str(REPO / "host/power/nebius-grant-power.sh"), "--tenant-id", "tenant-e00t",
              "--project-id", "project-e00p", "--instance-id", "computeinstance-e00test", "--for", "vm", "--out", str(out)]
    r = sh(*vgrant, env=env, check_rc=False)
    vcred = out / "rjob-vm-power.json"
    check(r.returncode == 0 and vcred.exists() and "vm/nebius-vm-setup.sh" in r.stdout
          and any("--name rjob-vm-power" in l for l in log.read_text().splitlines()),
          f"grant --for vm: one rjob-vm-power account, VM step printed {r.stderr[-200:]}")
    n_keys = sum("auth-public-key generate" in l for l in log.read_text().splitlines())
    r = sh(*vgrant, "--no-key", env=env, check_rc=False)
    check(r.returncode == 0 and n_keys == sum("auth-public-key generate" in l for l in log.read_text().splitlines())
          and "--alias <ssh-alias>" in r.stdout, "grant --no-key adds a permit without a new key")
    (st / "profiles").unlink(missing_ok=True)
    vdir = d / "vmconf"
    vsetup = ["bash", str(REPO / "vm/nebius-vm-setup.sh"), "--alias", "nbvm", "--project-id", "project-e00p",
              "--instance-id", "computeinstance-e00test", "--cli", str(stub)]
    venv = dict(env, RJOB_POWER_DIR=str(vdir))
    r = sh(*vsetup, env=venv, check_rc=False)
    check(r.returncode != 0 and "pass --credentials" in r.stderr, "vm setup needs the key the first time")
    r = sh(*vsetup, "--credentials", str(vcred), env=venv, check_rc=False)
    ptoml = vdir / "power.toml"
    check(r.returncode == 0 and not vcred.exists() and (vdir / "power/rjob-vm-power.json").exists()
          and oct(ptoml.stat().st_mode & 0o777) == "0o600", f"vm setup stores key and power.toml privately {r.stderr[-200:]}")
    r = sh(*vsetup[:3], "nbvm2", *vsetup[4:], env=venv, check_rc=False)
    import tomllib
    hosts = tomllib.loads(ptoml.read_text())["hosts"]
    check(r.returncode == 0 and set(hosts) == {"nbvm", "nbvm2"} and hosts["nbvm"]["nebius"]["profile"] == "rjob-vm-power"
          and "profile exists; reused" in r.stdout, "a second cloud VM reuses the profile and keeps the first entry")
    r = sh(*vsetup, env=dict(venv, STUB_IAM_RC="0"), check_rc=False)
    check(r.returncode != 0 and "broader" in r.stderr, "vm setup refuses a credential that can do more")
    r = sh(sys.executable, str(REPO / "client/rjob"), "power", "status", "nbvm", check_rc=False,
           env=dict(env, RJOB_POWER_CONFIG=str(ptoml)))
    row = r.stdout.splitlines()[1].split("\t") if r.returncode == 0 else [r.stderr]
    check(row[:2] == ["nbvm", "RUNNING"] and row[4] == "runner not answering yet",
          f"rjob power status reads the cloud state through the nebius provider {row}")


def wait_state_any(rj, job_id, states, timeout=30):
    t0 = time.time()
    while time.time() - t0 < timeout:
        st = json.loads(rj("status", job_id).stdout)
        if st["state"] in states:
            return st
        time.sleep(0.3)
    return st


def idempotency(main_repo):
    """#19: `rjob submit --idempotency-key`: one job per key, across hosts, crashes and retries."""
    import io, tarfile
    setup_host(TMP / "home-ia", "cpu_slots = 1\n")
    setup_host(TMP / "home-ib", "cpu_slots = 4\n")
    proj = TMP / "iproj"
    proj.mkdir()
    (proj / "rjob.toml").write_text('runs_dir = "runs"\n[[hosts]]\nalias = "ia"\n[[hosts]]\nalias = "ib"\n'
                                     '[[hosts]]\nalias = "deadhost"\n')
    bare = [sys.executable, str(REPO / "client/rjob")]
    state = TMP / "state"

    def rj(*args, env=None):
        return sh(*bare, *args, check_rc=False, env=env)

    def jobs_on(h):
        d = TMP / f"home-{h}/rjob/jobs"
        return sorted(p.name for p in d.iterdir()) if d.is_dir() else []

    def jsonl():
        p = state / "jobs.jsonl"
        return [json.loads(l) for l in p.read_text().splitlines()] if p.exists() else []

    def pins():
        d = state / "keys"
        return {json.loads(p.read_text())["key"]: json.loads(p.read_text()) for p in d.glob("*.json")} if d.is_dir() else {}

    def pin_file(key):
        import hashlib
        return state / "keys" / (hashlib.sha256(key.encode()).hexdigest() + ".json")

    def host_of(r):
        lines = [l for l in r.stderr.splitlines() if l.startswith("host: ")]
        return lines[0].split()[1] if lines else None

    def run_job(home, cmd, payload=b""):
        return subprocess.run([str(home / "rjob/bin/run-job")], input=payload, capture_output=True,
                              env=dict(os.environ, SSH_ORIGINAL_COMMAND=cmd, HOME=str(home)))

    def tarball(job):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            raw = json.dumps(job).encode()
            ti = tarfile.TarInfo("job.json")
            ti.size = len(raw)
            tar.addfile(ti, io.BytesIO(raw))
        return buf.getvalue()

    sleeper = "import time\ntime.sleep(float(open('t').read()))\n"
    sp = write_spec(proj / "jobs/k1", 'name = "k1"\n[resources]\ncpus = 1\n'
                    '[run]\nargv = ["python", "main.py"]\nfiles = ["main.py", "t"]\n', {"main.py": sleeper, "t": "30"})

    # no key: unchanged (no pin, no key fields)
    n0, p0 = len(jsonl()), dict(pins())
    r = rj("submit", str(sp), "--host", "ib")
    plain = r.stdout.strip()
    check(r.returncode == 0 and pins() == p0 and "idempotency_key" not in jsonl()[-1], "no key: no pin, no key field")
    st = json.loads((TMP / f"home-ib/rjob/jobs/{plain}/state.json").read_text())
    check("idempotency_key" not in st and "spec_fingerprint" not in st, "no key: host state.json unchanged")
    rj("cancel", plain)

    # first keyed submit
    r1 = rj("submit", str(sp), "--idempotency-key", "run-1")
    id1 = r1.stdout.strip()
    check(r1.returncode == 0 and host_of(r1) == "ia" and jobs_on("ia") == [id1], "keyed submit queues one job on ia")
    check(jsonl()[-1].get("idempotency_key") == "run-1" and jsonl()[-1]["id"] == id1, "jobs.jsonl records the key")
    hst = json.loads((TMP / f"home-ia/rjob/jobs/{id1}/state.json").read_text())
    check(pins()["run-1"]["id"] == id1 and hst.get("idempotency_key") == "run-1"
          and hst.get("spec_fingerprint") == pins()["run-1"]["fingerprint"],
          "pin and host state agree (client and host fingerprints equal)")
    wait_state_any(rj, id1, {"running"})
    jtext = (TMP / f"home-ia/rjob/jobs/{id1}/job.json").read_text()
    ptext = (TMP / f"home-ia/rjob/jobs/{id1}/provenance.json").read_text()
    check("idempotency" not in jtext and "fingerprint" not in jtext and "idempotency" not in ptext,
          "job.json and provenance.json carry no key fields")

    # retry from the pin: same id, nothing new, no duplicate jsonl line
    n1 = len(jsonl())
    r2 = rj("submit", str(sp), "--idempotency-key", "run-1")
    check(r2.returncode == 0 and r2.stdout.strip() == id1 and "nothing started" in r2.stderr, "retry returns the same id")
    check(jobs_on("ia") == [id1] and jobs_on("ib") == [plain] and len(jsonl()) == n1, "retry starts nothing, records nothing")

    # placement would now pick ib; a retry with local state lost still finds ia's job
    check(host_of(rj("submit", str(sp), "--dry-run")) == "ib", "busy ia: placement now picks ib")
    shutil.rmtree(state / "keys")
    r3 = rj("submit", str(sp), "--idempotency-key", "run-1")
    check(r3.returncode == 0 and r3.stdout.strip() == id1 and jobs_on("ib") == [plain],
          "lost local state: key found on ia via find-key, nothing on ib")
    check("deadhost" in r1.stderr and "not checked" in r1.stderr, "new key: unreachable host named in a warning")

    # another spec under the same key: exit 3, nothing queued (pin path and probe path)
    (sp.parent / "t").write_text("31")
    r = rj("submit", str(sp), "--idempotency-key", "run-1")
    check(r.returncode == 3 and "idempotency key conflict" in r.stderr, "changed overlay: conflict, exit 3")
    shutil.rmtree(state / "keys")
    r = rj("submit", str(sp), "--idempotency-key", "run-1")
    check(r.returncode == 3 and jobs_on("ia") == [id1] and jobs_on("ib") == [plain], "conflict found by probe; nothing queued")
    (sp.parent / "t").write_text("30")
    shutil.rmtree(state / "keys")
    r = rj("submit", str(sp), "--idempotency-key", "run-1", "--host", "ib")
    check(r.returncode != 0 and "is job" in r.stderr and jobs_on("ib") == [plain], "--host other than the key's host refused")
    rj("submit", str(sp), "--idempotency-key", "run-1")  # pin again

    # host side: atomic, conflict, stopping, hostile keys
    hjob = {"name": "h", "resources": {"cpus": 1}, "run": {"argv": ["python", "-c", "pass"], "files": []}, "runs_dir": "x"}
    ia = TMP / "home-ia"
    procs = [subprocess.Popen([str(ia / "rjob/bin/run-job")], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, env=dict(os.environ, SSH_ORIGINAL_COMMAND="submit run-h", HOME=str(ia)))
             for _ in range(3)]
    outs = [p.communicate(tarball(hjob))[0].decode().strip() for p in procs]
    check(len(set(outs)) == 1 and outs[0] in jobs_on("ia") and len(jobs_on("ia")) == 2, "concurrent host submits: one job")
    p = run_job(ia, "submit run-h", tarball(dict(hjob, name="other")))
    check(p.returncode == 2 and b"idempotency key conflict" in p.stderr, "host refuses a key with another spec")
    (ia / "rjob/power/stopping").write_text("x")
    p = run_job(ia, "submit run-h", tarball(hjob))
    check(p.returncode == 0 and p.stdout.decode().strip() == outs[0], "stopping host still answers a known key")
    p = run_job(ia, "submit run-new", tarball(hjob))
    check(p.returncode == 2 and b"host is stopping" in p.stderr, "stopping host refuses a new key")
    (ia / "rjob/power/stopping").unlink()
    for bad in ("../x", ".x", "a/b", "x" * 129):
        p = run_job(ia, f"submit {bad}", tarball(hjob))
        q = run_job(ia, f"find-key {bad}")
        check(p.returncode == 2 and q.returncode == 2, f"host rejects key {bad[:12]!r}")
    for bad in ("../x", "a b", ".x", "x" * 129):
        r = rj("submit", str(sp), "--idempotency-key", bad)
        check(r.returncode == 2 and "--idempotency-key" in r.stderr, f"client rejects key {bad[:12]!r}")
    check(len(jobs_on("ia")) == 2 and jobs_on("ib") == [plain], "rejected keys queued nothing")

    # crash after the pin, before the answer: the retry goes to the pinned host only
    pin_file("run-2").write_text(json.dumps({"key": "run-2", "fingerprint": "", "host": "ia", "id": None}))
    r = rj("submit", str(sp), "--idempotency-key", "run-2")
    id2 = r.stdout.strip()
    check(r.returncode == 0 and host_of(r) == "ia" and id2 in jobs_on("ia") and jobs_on("ib") == [plain],
          "pin without id: submitted on the pinned host, not by placement")
    pin_file("run-2").write_text(json.dumps({"key": "run-2", "fingerprint": "", "host": "ia", "id": None}))
    r = rj("submit", str(sp), "--idempotency-key", "run-2")
    check(r.returncode == 0 and r.stdout.strip() == id2 and len(jobs_on("ia")) == 3, "pin without id, job on host: same id")

    # concurrent client retries: one job
    procs = [subprocess.Popen(bare + ["submit", str(sp), "--idempotency-key", "run-3"], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True) for _ in range(3)]
    outs = [p.communicate()[0].strip() for p in procs]
    check(len(set(outs)) == 1 and outs[0] and len(jobs_on("ia")) + len(jobs_on("ib")) == 5, "concurrent keyed submits: one job")
    for jid in (id2, outs[0]):
        rj("cancel", jid)

    # dry run: read-only
    r = rj("submit", str(sp), "--idempotency-key", "run-dry", "--dry-run")
    check(r.returncode == 0 and "is new" in r.stderr and "run-dry" not in pins(), "dry run, new key: writes no pin")
    r = rj("submit", str(sp), "--idempotency-key", "run-1", "--dry-run")
    check(r.stdout.strip() == id1 and "would return it" in r.stderr, "dry run, known key: reports the job")

    # finished jobs keep their key; cleanup frees it
    rj("cancel", id1)
    r = rj("submit", str(sp), "--idempotency-key", "run-1")
    check(r.stdout.strip() == id1, "cancelled job: same id from the pin")
    shutil.rmtree(state / "keys")
    r = rj("submit", str(sp), "--idempotency-key", "run-1")
    check(r.stdout.strip() == id1 and "(cancelled)" in r.stderr, "cancelled job: same id from the host")
    rj("cleanup", "job", id1)
    q = run_job(ia, "find-key run-1")
    check(q.stdout.strip() == b"{}" and "run-1" not in pins(), "cleanup job frees the key on host and VM")

    # code jobs: the branch name is not part of the spec
    cspec = write_spec(TMP / "jobs/idem-code", f'name = "idem-code"\n[code]\npath = "{main_repo}"\n'
                       'build_steps = []\n[run]\nargv = ["python3", "-c", "pass"]\n')
    r = rj("submit", str(cspec), "--idempotency-key", "code-1", "--host", "ib")
    cid = r.stdout.strip()
    git(main_repo, "switch", "-q", "-c", "idem-other")
    shutil.rmtree(state / "keys")
    r = rj("submit", str(cspec), "--idempotency-key", "code-1", "--host", "ib")
    git(main_repo, "switch", "-q", "main")
    check(r.returncode == 0 and r.stdout.strip() == cid, "same SHA from another branch: same job")

    # old runner: unkeyed works, keyed refused before anything is shipped
    old = sh("git", "-C", str(REPO), "show", f"{OLD_RUNNER_REV}:host/run_job.py").stdout
    setup_host(TMP / "home-oldk", "", runner=old)
    lone = write_spec(TMP / "idem-lone", 'name = "lone"\n[resources]\ncpus = 1\n[run]\nargv = ["python", "-c", "pass"]\n')
    r = rj("submit", str(lone), "--host", "oldk")
    check(r.returncode == 0 and r.stdout.strip() in jobs_on("oldk"), "old runner: unkeyed submit works")
    r = rj("submit", str(lone), "--host", "oldk", "--idempotency-key", "old-1")
    check(r.returncode == 2 and "re-run host/install.sh" in r.stderr and len(jobs_on("oldk")) == 1
          and "old-1" not in pins(), "old runner: keyed submit refused, nothing queued, no pin")
    real = r.stderr.splitlines()[-1]
    r = rj("submit", str(lone), "--host", "oldk", "--idempotency-key", "old-1", "--dry-run")
    check(r.returncode == 2 and r.stderr.splitlines()[-1] == real and "old-1" not in pins(),
          f"old runner: keyed dry run fails with the submit's message ({r.returncode})")
    for extra in ([], ["--dry-run"]):
        r = rj("submit", str(lone), "--host", "deadhost", "--idempotency-key", "dead-1", *extra)
        check(r.returncode == 75 and "retry later" in r.stderr and "dead-1" not in pins(),
              f"unreachable host, keyed {extra}: exit 75, no pin ({r.returncode})")
    pin_file("run-4").write_text(json.dumps({"key": "run-4", "fingerprint": "", "host": "deadhost", "id": None}))
    r = rj("submit", str(sp), "--idempotency-key", "run-4", "--dry-run")
    check(r.returncode == 75 and pins()["run-4"]["host"] == "deadhost", "dry run on an unreachable pinned host: exit 75, pin kept")
    check("is new" not in r.stderr, "and does not call the key new")

    # a submit that failed without a clear refusal leaves the pin; the dry run settles it
    runner = TMP / "home-ib/rjob/bin/run_job.py"
    text = runner.read_text()
    crash = 'def cmd_submit(key: str = "") -> None:\n'
    assert crash in text
    runner.write_text(text.replace(crash, crash + '    raise RuntimeError("boom")\n'))
    r = rj("submit", str(sp), "--idempotency-key", "run-5", "--host", "ib")
    runner.write_text(text)
    pin5 = pin_file("run-5").read_bytes()
    check(r.returncode not in (0, 2) and json.loads(pin5)["id"] is None, f"runner crash: pin without an id stays ({r.returncode})")
    dry5 = ("submit", str(sp), "--idempotency-key", "run-5", "--dry-run")
    for extra in ([], ["--strict-key"]):
        r = rj(*dry5, *extra)
        check(r.returncode == 0 and "idempotency key run-5 is new" in r.stderr and pin_file("run-5").read_bytes() == pin5,
              f"dry run after it {extra}: is new, pin unchanged ({r.returncode}) {r.stderr[-200:]}")
    import fcntl
    for key in ("run-5", "run-6"):  # with a pin, and before the other submit wrote one
        with open(pin_file(key).with_suffix(".lock"), "w") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            r = rj("submit", str(sp), "--idempotency-key", key, "--dry-run", "--host", "ib")
            check(r.returncode == 0 and "is in progress" in r.stderr and "is new" not in r.stderr,
                  f"dry run during another submit of {key}: not called new {r.stderr[-200:]}")
        r = rj("submit", str(sp), "--idempotency-key", key, "--dry-run", "--host", "ib")
        check("is new" in r.stderr, f"{key}: called new once that submit has ended")
    id5 = rj("submit", str(sp), "--idempotency-key", "run-5").stdout.strip()
    pin_file("run-5").write_bytes(pin5)
    r = rj(*dry5)
    check(r.returncode == 0 and r.stdout.strip() == id5 and "is new" not in r.stderr and pin_file("run-5").read_bytes() == pin5,
          "dry run, pin without id, job on the host: prints its id, pin unchanged")
    rj("cancel", id5)


def lifecycle(main_repo, sub):
    runs = TMP / "runs"

    # --- code job: push repo + submodule, build, overlay config, fetch
    spec = write_spec(TMP / "jobs/code", f'''
name = "code-job"
runs_dir = "{runs}"
[code]
path = "{main_repo}"
build_steps = [["python3", "-c", "open('built.txt','w').write('built')"]]
[resources]
device = "cpu"
cpus = 2
[run]
argv = ["python", "main.py"]
outputs = "output"
files = ["configs/c.json"]
''', {"configs/c.json": '{"msg": "overlay-config"}'})
    dry = json.loads(rjob("submit", str(spec), "--dry-run").stdout)
    check(dry["code"]["submodules"]["ext/sub"]["repo"] == "subrepo", "dry-run resolves submodule repo name")
    jid = rjob("submit", str(spec)).stdout.strip()
    st = json.loads(rjob("wait", jid, "--interval", "0.3").stdout)
    check(st["state"] == "done", f"code job done ({st['state']})")
    out = rjob("fetch", jid).stdout
    res = (runs / jid / "outputs/result.txt").read_text()
    check(res == "overlay-config lib-v1 built 2", f"result uses overlay, submodule, build, cpus ({res!r})")
    check("3 fetched" in out, "first fetch downloads 3 files")
    check("0 fetched, 3 already present" in rjob("fetch", jid).stdout, "second fetch is a no-op (resume)")
    (runs / jid / "outputs/sub/big.bin").write_bytes(b"corrupt")
    check("1 fetched" in rjob("fetch", jid).stdout, "corrupted file is re-fetched")
    inc = rjob("fetch", jid, "--dest", str(TMP / "inc"), "--include", "*.json").stdout
    check("1 fetched" in inc and not (TMP / "inc/outputs/result.txt").exists(), "--include fetches subset")
    prov = json.loads((runs / jid / "provenance.json").read_text())
    check(prov["code"]["sha"] == git(main_repo, "rev-parse", "HEAD"), "provenance has repo sha")
    check(prov["code"]["submodules"]["ext/sub"]["sha"] == git(sub, "rev-parse", "HEAD"), "provenance has submodule sha")
    check(len(prov["inputs"]["configs/c.json"]) == 64, "provenance hashes overlaid inputs")
    check(not (main_repo / "output").exists(), "local repo untouched")
    srcs = list((HOSTHOME / "rjob/builds").glob("mainrepo@*/src"))
    check(len(srcs) == 1 and not (srcs[0] / "output").exists()
          and json.loads((srcs[0] / "configs/c.json").read_text())["msg"] == "repo-config",
          "shared build tree not written by the job")
    check(sh("git", "-C", str(main_repo), "for-each-ref", "refs/rjob").stdout == "", "temporary push refs removed")

    # --- build reuse
    jid2 = rjob("submit", str(spec)).stdout.strip()
    rjob("wait", jid2, "--interval", "0.3")
    check("reusing build" in rjob("logs", jid2).stdout, "second job reuses the build")

    # --- dirty tree refused
    (main_repo / "main.py").write_text("# dirty\n")
    r = rjob("submit", str(spec), check_rc=False)
    check(r.returncode != 0 and "uncommitted" in r.stderr, "dirty tree refused")
    git(main_repo, "checkout", "main.py")

    # --- submodule override -> new build, new sha
    (sub / "lib.txt").write_text("lib-v2\n")
    git(sub, "commit", "-qam", "sub v2")
    v2 = git(sub, "rev-parse", "HEAD")
    git(main_repo / "ext/sub", "fetch", "-q", "origin")
    spec_ov = Path(str(spec).replace("code/job.toml", "code/job_ov.toml"))
    spec_ov.write_text(spec.read_text() + f'\n[code.submodules."ext/sub"]\nsha = "{v2}"\n')
    jid3 = rjob("submit", str(spec_ov)).stdout.strip()
    rjob("wait", jid3, "--interval", "0.3", check_rc=False)
    rjob("fetch", jid3)
    check((runs / jid3 / "outputs/result.txt").read_text().split()[1] == "lib-v2", "submodule override builds v2")
    check(len(list((HOSTHOME / "rjob/builds").glob("mainrepo@*"))) == 2, "override gets its own build")

    # --- script jobs: queue, cancel, timeout
    sleeper = "import time, os\nos.makedirs('outputs', exist_ok=True)\ntime.sleep(float(open('t').read()))\n"
    ids = []
    for i in range(3):
        s = write_spec(TMP / f"jobs/s{i}", f'''
name = "sleep{i}"
runs_dir = "{runs}"
[resources]
cpus = 1
[run]
argv = ["python", "main.py"]
files = ["main.py", "t"]
''', {"main.py": sleeper, "t": "30"})
        ids.append(rjob("submit", str(s)).stdout.strip())
    time.sleep(1.5)
    states = [json.loads(rjob("status", i).stdout)["state"] for i in ids]
    check(states[:2] == ["running", "running"] and states[2] == "queued", f"cpu slots respected {states}")
    check("cancelled" in rjob("cancel", ids[0]).stdout, "cancel running job")
    st = wait_state(ids[2], {"running"}, 15)
    check(st["state"] == "running", "queued job starts after cancel frees a slot")
    pg = json.loads(rjob("status", ids[0]).stdout).get("child_pgid")
    alive = subprocess.run(["kill", "-0", str(pg)], capture_output=True).returncode == 0
    check(not alive, "cancelled job's process is gone")
    for i in ids[1:]:
        rjob("cancel", i)

    s = write_spec(TMP / "jobs/to", f'''
name = "timeout"
runs_dir = "{runs}"
[resources]
timeout_hours = 0.0005
[run]
argv = ["python", "main.py"]
files = ["main.py", "t"]
''', {"main.py": sleeper, "t": "60"})
    jt = rjob("submit", str(s)).stdout.strip()
    st = wait_state(jt, {"timeout", "failed", "done"}, 30)
    check(st["state"] == "timeout", f"timeout enforced ({st['state']})")

    # --- data upload
    big = TMP / "input.bin"
    big.write_bytes(os.urandom(200000))
    ref = rjob("put-data", str(big)).stdout.strip()
    check(ref.startswith("sha256:") and rjob("put-data", str(big)).stdout.strip() == ref, "put-data idempotent")
    s = write_spec(TMP / "jobs/data", f'''
name = "data"
runs_dir = "{runs}"
[data]
"inputs/x.bin" = "{big}"
[run]
argv = ["python", "main.py"]
files = ["main.py"]
''', {"main.py": "import os,hashlib\nos.makedirs('outputs', exist_ok=True)\nopen('outputs/h','w').write(hashlib.sha256(open('inputs/x.bin','rb').read()).hexdigest())\n"})
    jd = rjob("submit", str(s)).stdout.strip()
    rjob("wait", jd, "--interval", "0.3", check_rc=False)
    rjob("fetch", jd)
    check("sha256:" + (runs / jd / "outputs/h").read_text() == ref, "data input visible to job")

    # --- hostile commands over the locked channel
    hostile = ["", "ls", "bash -c id", "status ../../etc", "status 1;id", f"logs {jid} 10;id",
               "_supervise " + jid, "_tick", "push ../x", "push a/b", "has x notasha",
               "cleanup job ..", "fetch $(id)", "logs 20990101-000000-abcdef", "status " + jid + " extra", "status 'x"]
    bad = [c for c in hostile if host(c).returncode != 2]
    check(not bad, f"hostile commands rejected {bad}")
    p = subprocess.run([str(HOSTHOME / "rjob/bin/run-job")], input=b"../job.json\n", capture_output=True,
                       env=dict(os.environ, SSH_ORIGINAL_COMMAND=f"fetch {jid}", HOME=str(HOSTHOME)))
    check(p.returncode == 2, "fetch path traversal rejected")
    # a comma in an output name is legal (C3r2|2,2|8 style ids); paths travel on stdin, not argv
    jdir = HOSTHOME / "rjob/jobs" / jid
    cdir = jdir / "work" / json.loads((jdir / "job.json").read_text())["run"].get("outputs", "outputs")
    (cdir / "a,b").mkdir(parents=True, exist_ok=True)
    (cdir / "a,b/x,y.txt").write_text("comma")
    env = dict(os.environ, SSH_ORIGINAL_COMMAND=f"fetch {jid}", HOME=str(HOSTHOME))
    p = subprocess.run([str(HOSTHOME / "rjob/bin/run-job")], input=b"a,b/x,y.txt\n", capture_output=True, env=env)
    import io, tarfile
    names = tarfile.open(fileobj=io.BytesIO(p.stdout), mode="r:gz").getnames() if p.returncode == 0 else []
    check(names == ["a,b/x,y.txt"], f"fetch accepts a comma in an output path")
    p = subprocess.run([str(HOSTHOME / "rjob/bin/run-job")], input=b"a,b/../x\n", capture_output=True, env=env)
    check(p.returncode == 2, "comma path with .. still rejected")
    git(main_repo, "update-ref", "refs/heads/evil", "HEAD")
    bundle = subprocess.run(["git", "-C", str(main_repo), "bundle", "create", "-", "refs/heads/evil"],
                            capture_output=True).stdout
    git(main_repo, "update-ref", "-d", "refs/heads/evil")
    p = subprocess.run([str(HOSTHOME / "rjob/bin/run-job")], input=bundle, capture_output=True,
                       env=dict(os.environ, SSH_ORIGINAL_COMMAND="push mainrepo", HOME=str(HOSTHOME)))
    check(p.returncode == 2, "bundle with non-rjob refs rejected")

    info = json.loads(rjob("info").stdout)
    check(info["slots"]["cpu"] == 2 and "builds" in info, "info reports slots and builds")
    print(rjob("list").stdout)


def paths(main_repo):
    """#24: declared paths are checked before anything is shipped or built, output names when the job ends."""
    import io, tarfile
    from importlib.machinery import SourceFileLoader
    from importlib.util import module_from_spec, spec_from_loader
    cl = load_client()
    ms = spec_from_loader("run_job_mod", SourceFileLoader("run_job_mod", str(REPO / "host/run_job.py")))
    hr = module_from_spec(ms)
    ms.loader.exec_module(hr)
    runs = TMP / "runs"
    bad_jobs = {
        "file with a space": {"files": ["a b"]}, "file with |": {"files": ["a|b"]}, "absolute file": {"files": ["/etc/x"]},
        "file with ..": {"files": ["../x"]}, "file with newline": {"files": ["x\n"]}, "long name": {"files": ["x" * 256]},
        "file is .": {"files": ["."]}, "files not a list": {"files": "abc"}, "outputs with ..": {"outputs": "../out"},
        "outputs with |": {"outputs": "o|t"}, "outputs is an input": {"files": ["out"], "outputs": "out"},
        "outputs under an input": {"files": ["out"], "outputs": "out/x"}, "input under an input": {"files": ["a", "a/b"]},
        "same path spelled twice": {"files": ["a", "./a"]}, "outputs not a string": {"outputs": 3},
    }
    for what, run in bad_jobs.items():
        job = {"run": {"argv": ["true"], **run}}
        check(cl.path_error(job) and cl.path_error(job) == hr.path_error(job), f"path_error: {what} ({hr.path_error(job)})")
    for what, job in {"bad data name": {"run": {}, "data": {"a b": "x"}},
                      "data is an overlay": {"run": {"files": ["a"]}, "data": {"a": "x"}},
                      "bad submodule": {"run": {}, "code": {"submodules": {"ext/s b": {}}}}}.items():
        check(cl.path_error(job) and cl.path_error(job) == hr.path_error(job), f"path_error: {what}")
    good = {"run": {"files": ["configs/c.json", "outputs/seed.txt", "a", "a"], "outputs": "outputs"},
            "data": {"data/x.bin": "x"}, "code": {"submodules": {"cpp/tcgraph": {}}}}
    check(cl.path_error(good) is None and hr.path_error(good) is None, "path_error: ordinary jobs pass, outputs may hold an input")
    check(cl.path_error({"run": {"outputs": "."}}) is None, "path_error: outputs may be the work dir")

    # client: refused before any host is asked (deadhost would exit 75)
    for what, text in {"outputs": '[run]\nargv = ["true"]\noutputs = "o|t"\n', "file": '[run]\nargv = ["true"]\nfiles = ["a b"]\n',
                       "data": '[data]\n"a b" = "job.toml"\n[run]\nargv = ["true"]\n',
                       "repo name": f'[code]\npath = "{main_repo}"\nrepo = "a b"\n[run]\nargv = ["true"]\n',
                       "submodule repo name": f'[code]\npath = "{main_repo}"\n[code.submodules."ext/sub"]\nrepo = "a/b"\n[run]\nargv = ["true"]\n',
                       "job.json": '[run]\nargv = ["true"]\nfiles = ["job.json"]\n', "argv": '[run]\nargv = []\n'}.items():
        s = write_spec(TMP / "jobs/badpath", text, {"a b": "", "job.json": "{}"})
        for extra in ([], ["--dry-run"], ["--dry-run", "--idempotency-key", "bp"]):
            r = sh(*RJOB[:2], "--host", "deadhost", "submit", str(s), *extra, check_rc=False)
            check(r.returncode == 2 and "Traceback" not in r.stderr, f"client refuses a bad {what} {extra} ({r.returncode})")
    # host: refused at submit, nothing queued
    njobs = lambda: len(list((HOSTHOME / "rjob/jobs").glob("*")))
    n = njobs()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        raw = json.dumps({"name": "x", "run": {"argv": ["true"], "files": [], "outputs": "o|t"}}).encode()
        ti = tarfile.TarInfo("job.json")
        ti.size = len(raw)
        tar.addfile(ti, io.BytesIO(raw))
    p = subprocess.run([str(HOSTHOME / "rjob/bin/run-job")], input=buf.getvalue(), capture_output=True,
                       env=dict(os.environ, SSH_ORIGINAL_COMMAND="submit", HOME=str(HOSTHOME)))
    check(p.returncode == 2 and b"bad run.outputs path" in p.stderr and njobs() == n, "host refuses a bad outputs path at submit")

    # output names: every allowed character survives a round trip
    chars = "".join(chr(c) for c in range(32, 127) if chr(c) not in "/\\")
    names = ["cc.t1625.LW4|cc|s1.jsonl.gz", "with space.txt", "a b/c  d|e.txt", "x" + chars + "x", "-dash", "[g]*.txt"]
    main_py = ("import json, os\nfor n in json.load(open('names.json')):\n    p = os.fsencode('outputs/') + n.encode('latin-1')\n"
               "    os.makedirs(os.path.dirname(p), exist_ok=True)\n    open(p, 'w').write('v')\n")

    def run(name, outs, tail="", state="done"):
        s = write_spec(TMP / "jobs" / name, f'name = "{name}"\nruns_dir = "{runs}"\n[run]\nargv = ["python", "main.py"]\n'
                       'files = ["main.py", "names.json"]\n', {"main.py": main_py + tail, "names.json": json.dumps(outs)})
        jid = rjob("submit", str(s)).stdout.strip()
        return jid, wait_state(jid, {"done", "failed", "timeout"}, 30)

    jid, st = run("names-ok", names)
    check(st["state"] == "done" and "bad_outputs" not in st, f"names with spaces, | and all printable ASCII: done {st.get('error')}")
    r = rjob("fetch", jid, check_rc=False)
    got = sorted(str(p.relative_to(runs / jid / "outputs")) for p in (runs / jid / "outputs").rglob("*") if p.is_file())
    check(r.returncode == 0 and got == sorted(names) and "warning" not in r.stderr, f"and all are fetched {r.stderr[-200:]}")
    check("0 fetched" in rjob("fetch", jid).stdout, "fetch again: already present")
    rjob("cleanup", "job", jid)

    bad = ["new\nline", "back\\slash", " lead", "trail ", "d /x", "caf\u00e9", "tab\t"]
    jid, st = run("names-bad", ["good.txt"] + bad)
    jdir = HOSTHOME / "rjob/jobs" / jid
    check(st["state"] == "failed" and st["exit_code"] == 0 and st["bad_outputs_total"] == len(bad)
          and "output names rjob cannot fetch: " in st["error"] and "and 2 more" in st["error"],
          f"unfetchable names fail the job, with the names {st.get('error')}")
    check(json.loads((jdir / "provenance.json").read_text())["state"] == "failed", "provenance agrees with the state")
    r = rjob("fetch", jid, check_rc=False)
    got = [str(p.relative_to(runs / jid / "outputs")) for p in (runs / jid / "outputs").rglob("*") if p.is_file()]
    check(r.returncode == 0 and got == ["good.txt"] and "7 files not fetched and left on testhost" in r.stderr,
          f"fetch gets the valid files, warns, exits 0 {r.stderr[-200:]}")
    r = rjob("cleanup", "job", jid, check_rc=False)
    check(r.returncode == 2 and "--force" in r.stderr and jdir.is_dir(), f"cleanup keeps files that exist only there {r.stderr}")
    check(host(f"cleanup job {jid} yes").returncode == 2 and jdir.is_dir(), "cleanup: only the word force forces")
    check("removed" in rjob("cleanup", "job", jid, "--force").stdout and not jdir.exists(), "cleanup --force removes the job")

    jid, st = run("names-fail", ["b\\d"], "raise SystemExit(3)\n")
    check(st["state"] == "failed" and st["exit_code"] == 3 and "error" in st, "a failed job keeps its exit code and names them too")
    # a job that ended under an older runner: done, with the bad name in its manifest
    jid, st = run("names-legacy", ["ok.txt"])
    jdir = HOSTHOME / "rjob/jobs" / jid
    m = json.loads((jdir / "manifest.json").read_text())
    (jdir / "manifest.json").write_text(json.dumps(m + [dict(m[0], path="b\\d")]))
    r = rjob("fetch", jid, check_rc=False)
    check(r.returncode == 0 and "1 files not fetched" in r.stderr and (runs / jid / "outputs/ok.txt").is_file(),
          f"legacy manifest: valid files fetched, the rest named {r.stderr[-200:]}")
    check(rjob("cleanup", "job", jid, check_rc=False).returncode == 2, "legacy manifest: cleanup keeps the job too")

    # names that are one file on a case-insensitive drive: none of them is fetched
    for names, want in ((["a.txt", "A.txt", "ok.txt"], ["A.txt", "a.txt"]), (["a", "A/b", "A/c/d", "ab"], ["A/b", "A/c/d", "a"]),
                        (["x/F", "X/f/g"], ["X/f/g", "x/F"]), (["D/x", "d/y"], []), (["a", "b/a", "B/A2"], [])):
        ok, no = hr.split_output_names(names)
        check(sorted(no) == want and sorted(ok + no) == sorted(names), f"case collisions in {names}: {no}")
    clash = ["a.txt", "A.txt", "f", "F/g"]
    jid, st = run("names-case", clash + ["ok.txt", "D/x", "d/y"])
    jdir = HOSTHOME / "rjob/jobs" / jid
    check(st["state"] == "failed" and sorted(st["bad_outputs"]) == sorted(clash)
          and st["error"].startswith("output names that differ only in case: "), f"case collisions fail the job {st.get('error')}")
    r = rjob("fetch", jid, check_rc=False)
    got = sorted(str(p.relative_to(runs / jid / "outputs")) for p in (runs / jid / "outputs").rglob("*") if p.is_file())
    check(r.returncode == 0 and got == ["D/x", "d/y", "ok.txt"] and "differ only in case" in r.stderr, f"the others are fetched {got}")
    check(rjob("cleanup", "job", jid, check_rc=False).returncode == 2 and jdir.is_dir(), "cleanup keeps the colliding files")
    jid, st = run("names-both", ["b\\d", "a.txt", "A.txt"])
    check("cannot fetch: 'b" in st["error"] and "; output names that differ only in case: " in st["error"], f"both reasons named {st['error']}")
    # the same files listed by an older runner's manifest
    jid, st = run("names-case-legacy", ["ok.txt"])
    jdir = HOSTHOME / "rjob/jobs" / jid
    m = json.loads((jdir / "manifest.json").read_text())
    (jdir / "manifest.json").write_text(json.dumps(m + [dict(m[0], path="a.txt"), dict(m[0], path="A.txt")]))
    r = rjob("fetch", jid, check_rc=False)
    check(r.returncode == 0 and "2 files not fetched" in r.stderr and (runs / jid / "outputs/ok.txt").is_file()
          and rjob("cleanup", "job", jid, check_rc=False).returncode == 2, f"legacy manifest: collisions left out and kept {r.stderr[-200:]}")

    # a fetch that damages a file already present (an older runner, a case-insensitive drive), simulated by a hard link
    s = write_spec(TMP / "jobs/damage", f'runs_dir = "{runs}"\n[run]\nargv = ["python", "main.py"]\nfiles = ["main.py"]\n',
                   {"main.py": "import os\nos.makedirs('outputs', exist_ok=True)\nfor n in 'one', 'two':\n    open('outputs/' + n, 'w').write(n)\n"})
    jid = rjob("submit", str(s)).stdout.strip()
    wait_state(jid, {"done"}, 30)
    rjob("fetch", jid)
    o = runs / jid / "outputs"
    (o / "two").unlink()
    os.link(o / "one", o / "two")
    r = rjob("fetch", jid, check_rc=False)
    check((o / "one").read_text() == "two" and r.returncode == 1 and "checksum mismatch: ['one']" in r.stderr,
          f"a present file damaged by the fetch: exit 1 ({r.returncode}) {r.stderr[-200:]}")

    # a runner that predates all this: cleanup --force still works
    old = sh("git", "-C", str(REPO), "show", f"{OLD_RUNNER_REV}:host/run_job.py").stdout
    setup_host(TMP / "home-oldp", "", runner=old)
    s = write_spec(TMP / "jobs/oldp", '[run]\nargv = ["python", "-c", "pass"]\n')
    ro = lambda *a: sh(*RJOB[:2], "--host", "oldp", *a)
    jid = ro("submit", str(s)).stdout.strip()
    wait_state_any(ro, jid, {"done"})
    check("removed" in ro("cleanup", "job", jid, "--force").stdout, "old runner: cleanup --force falls back to cleanup")


def main():
    setup_host()
    main_repo, sub = setup_repos()
    sections = {"lifecycle": lambda: lifecycle(main_repo, sub), "multi_host": multi_host,
                "power": lambda: (autostop(), rjob_power()),   # rjob_power reuses autostop's host
                "start_on_submit": start_on_submit, "nebius": nebius_setup_scripts,
                "idempotency": lambda: idempotency(main_repo), "paths": lambda: paths(main_repo)}
    names = sys.argv[1:] or list(sections)
    if unknown := [n for n in names if n not in sections]:
        sys.exit(f"unknown section {unknown}; have {list(sections)}")
    for name in names:
        sections[name]()
    print(f"\n{len(FAILS)} failures" if FAILS else "\nall checks passed")
    if not FAILS:
        shutil.rmtree(TMP, ignore_errors=True)
    else:
        print("scratch kept at", TMP)
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
