"""Everything the CLI and the dashboard do: machines, launching shifts, reading state.

Design rule: the remote machine needs nothing but an SSH login and Docker. All
remote work is plain shell piped through the user's own `ssh`, so anything in
~/.ssh/config (aliases, jump hosts, agents, keys) just works.
"""
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import tarfile
import tempfile
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

PKG = Path(__file__).resolve().parent
TERMINAL = ("succeeded", "out_of_budget", "stalled", "blocked", "stopped", "failed")

# credentials forwarded into the sandbox automatically when present locally
AGENT_ENV = {
    "claude": ["ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL",
               "ANTHROPIC_MODEL", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX"],
    "codex": ["OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL"],
    "gemini": ["GEMINI_API_KEY", "GOOGLE_API_KEY"],
    "custom": [],
}
AGENT_REQUIRED = {
    "claude": (["ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK",
                "CLAUDE_CODE_USE_VERTEX"],
               "Set ANTHROPIC_API_KEY, or run `claude setup-token` and set CLAUDE_CODE_OAUTH_TOKEN to use your "
               "Claude subscription."),
    "codex": (["OPENAI_API_KEY", "CODEX_API_KEY"], "Set OPENAI_API_KEY."),
    "gemini": (["GEMINI_API_KEY", "GOOGLE_API_KEY"], "Set GEMINI_API_KEY."),
}


class NightshiftError(Exception):
    """An error with a message meant for the user."""


# ----------------------------------------------------------------------------
# local config
# ----------------------------------------------------------------------------

def home():
    p = Path(os.environ.get("NIGHTSHIFT_HOME") or (Path.home() / ".nightshift"))
    p.mkdir(parents=True, exist_ok=True)
    return p


def load_config():
    path = home() / "config.json"
    cfg = {}
    if path.exists():
        try:
            cfg = json.loads(path.read_text())
        except ValueError:
            raise NightshiftError("%s is not valid JSON" % path)
    cfg.setdefault("machines", {})
    cfg.setdefault("default_machine", None)
    cfg.setdefault("slack", {})
    return cfg


def save_config(cfg):
    path = home() / "config.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2))
    os.chmod(str(tmp), 0o600)
    os.replace(str(tmp), str(path))


def env_file_values():
    """KEY=VALUE lines from ~/.nightshift/env: a place to keep agent credentials."""
    values = {}
    path = home() / "env"
    if path.exists():
        for line in path.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                values[k.strip().replace("export ", "")] = v.strip().strip('"').strip("'")
    return values


def registry_dir():
    p = home() / "runs"
    p.mkdir(exist_ok=True)
    return p


def registry_load(run_id):
    try:
        return json.loads((registry_dir() / (run_id + ".json")).read_text())
    except (OSError, ValueError):
        return None


def registry_all():
    out = {}
    for p in registry_dir().glob("*.json"):
        try:
            out[p.stem] = json.loads(p.read_text())
        except ValueError:
            continue
    return out


# ----------------------------------------------------------------------------
# machines
# ----------------------------------------------------------------------------

class Machine:
    """A place that can run sandboxes: an SSH destination, or this computer."""

    def __init__(self, name, dest=None, port=None, identity=None, docker="docker", **_):
        self.name = name
        self.dest = dest
        self.port = port
        self.identity = identity
        self.docker = docker or "docker"

    @property
    def is_local(self):
        return not self.dest

    @property
    def base(self):
        """Shell expression for the directory that holds run directories."""
        if self.is_local:
            return shlex.quote(str(home() / "sandboxes"))
        return '"$HOME/.nightshift/runs"'

    def to_dict(self):
        return {"dest": self.dest, "port": self.port, "identity": self.identity, "docker": self.docker}

    def ssh_argv(self, tty=False):
        argv = ["ssh", "-o", "ConnectTimeout=15", "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=4",
                "-o", "StrictHostKeyChecking=accept-new"]
        if not tty:
            argv += ["-o", "BatchMode=yes"]
        cm = control_dir()
        if cm:  # share one SSH connection so that polling is fast
            argv += ["-o", "ControlMaster=auto", "-o", "ControlPath=%s/%%C" % cm, "-o", "ControlPersist=120"]
        if self.port:
            argv += ["-p", str(self.port)]
        if self.identity:
            argv += ["-i", os.path.expanduser(self.identity)]
        if tty:
            argv.append("-t")
        return argv + [self.dest]

    def argv(self, script, tty=False):
        script = "export DOCKER=%s BASE=%s\n%s" % (shlex.quote(self.docker), self.base, script)
        if self.is_local:
            return ["bash", "-c", script]
        return self.ssh_argv(tty) + ["bash -c " + shlex.quote(script)]

    def run(self, script, stdin=None, timeout=180, text=True):
        """Run a shell script on the machine. `stdin` may be bytes or an open file.
        Returns (returncode, stdout, stderr). Inside the script $DOCKER and $BASE are set."""
        kwargs = {}
        if isinstance(stdin, (bytes, bytearray)):
            kwargs["input"] = bytes(stdin)
        else:
            kwargs["stdin"] = stdin if stdin is not None else subprocess.DEVNULL
        try:
            proc = subprocess.run(self.argv(script), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  timeout=timeout, **kwargs)
        except subprocess.TimeoutExpired:
            raise NightshiftError("Timed out talking to machine '%s'" % self.name)
        except FileNotFoundError as exc:
            raise NightshiftError("Could not run %s: is it installed?" % exc.filename)
        out, err = proc.stdout, proc.stderr.decode("utf-8", "replace")
        return proc.returncode, (out.decode("utf-8", "replace") if text else out), err

    def must(self, script, what, **kw):
        rc, out, err = self.run(script, **kw)
        if rc != 0:
            detail = (err.strip() or (out.strip() if isinstance(out, str) else ""))[-1500:]
            if rc == 255 and not self.is_local:
                raise NightshiftError("Cannot reach machine '%s' over SSH (%s).\n%s" % (self.name, self.dest, detail))
            raise NightshiftError("%s failed on machine '%s':\n%s" % (what, self.name, detail))
        return out

    def stream(self, script, stdin=None):
        """Run a script and let its output flow to our terminal. Returns the exit code."""
        kwargs = {"input": stdin} if isinstance(stdin, (bytes, bytearray)) else {"stdin": subprocess.DEVNULL}
        try:
            return subprocess.run(self.argv(script), **kwargs).returncode
        except KeyboardInterrupt:
            return 130


def control_dir():
    """Directory for SSH connection-sharing sockets, or None if unavailable.
    Unix socket paths are limited to ~104 bytes, so long home directories fall back to /tmp."""
    if os.name == "nt":
        return None
    for cand in (home() / "cm", Path("/tmp") / ("nightshift-%d" % os.getuid())):
        if len(str(cand)) + 60 > 104:  # "/" + 40 char hash + ssh's temporary suffix
            continue
        try:
            cand.mkdir(mode=0o700, parents=True, exist_ok=True)
            if cand.stat().st_uid == os.getuid():
                return cand
        except OSError:
            continue
    return None


def get_machine(name=None, cfg=None):
    cfg = cfg or load_config()
    if name is None:
        name = cfg.get("default_machine")
        if name is None:
            if len(cfg["machines"]) == 1:
                name = next(iter(cfg["machines"]))
            elif not cfg["machines"]:
                raise NightshiftError(
                    "No machine registered yet. Add one you can already SSH into:\n\n"
                    "    nightshift machine add mybox ubuntu@ec2-12-34-56-78.compute.amazonaws.com\n\n"
                    "or use --on local to run in Docker on this computer.")
            else:
                raise NightshiftError("Several machines are registered; pick one with --on NAME (%s)"
                                      % ", ".join(sorted(cfg["machines"])))
    if name == "local":
        return Machine("local")
    if name not in cfg["machines"]:
        raise NightshiftError("Unknown machine '%s'. Registered: %s" % (name, ", ".join(sorted(cfg["machines"])) or "none"))
    return Machine(name, **cfg["machines"][name])


def all_machines(cfg=None):
    cfg = cfg or load_config()
    machines = [Machine(n, **m) for n, m in sorted(cfg["machines"].items())]
    if (home() / "sandboxes").exists() or not machines:
        machines.append(Machine("local"))
    return machines


CHECK_SCRIPT = r"""
echo "os=$(uname -sm)"
echo "cpus=$( (nproc || sysctl -n hw.ncpu) 2>/dev/null)"
echo "mem_kb=$( (awk '/MemTotal/{print $2}' /proc/meminfo) 2>/dev/null)"
echo "disk_kb=$(df -Pk "$HOME" 2>/dev/null | awk 'NR==2{print $4}')"
echo "gpu=$( (nvidia-smi --query-gpu=name --format=csv,noheader | head -1) 2>/dev/null)"
if docker info >/dev/null 2>&1; then echo "docker=docker"
elif sudo -n docker info >/dev/null 2>&1; then echo "docker=sudo docker"
elif command -v docker >/dev/null 2>&1; then echo "docker=denied"
else echo "docker=missing"; fi
echo "docker_version=$( (docker --version | sed 's/Docker version \([^,]*\).*/\1/') 2>/dev/null)"
"""


def check_machine(machine):
    """Probe a machine. Returns a dict of facts; raises NightshiftError if unreachable."""
    out = machine.must(CHECK_SCRIPT, "Machine check", timeout=60)
    info = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    info["mem_gb"] = round(int(info.get("mem_kb") or 0) / 1048576, 1)
    info["disk_gb"] = round(int(info.get("disk_kb") or 0) / 1048576, 1)
    return info


def install_docker(machine):
    return machine.stream("curl -fsSL https://get.docker.com | sudo sh && sudo usermod -aG docker \"$USER\" || true")


# ----------------------------------------------------------------------------
# launching a shift
# ----------------------------------------------------------------------------

def parse_duration(text):
    """'8h', '90m', '1h30m', '45s' -> seconds."""
    text = str(text).strip().lower()
    parts = re.findall(r"(\d+(?:\.\d+)?)\s*([dhms])", text)
    if not parts or "".join(a + b for a, b in parts) != text.replace(" ", ""):
        raise NightshiftError("Cannot read duration '%s'. Use forms like 8h, 90m or 1h30m." % text)
    return int(sum(float(n) * {"d": 86400, "h": 3600, "m": 60, "s": 1}[u] for n, u in parts))


def fmt_dur(seconds):
    seconds = int(max(0, seconds or 0))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return "%dh %02dm" % (h, m)
    if m:
        return "%dm %02ds" % (m, s)
    return "%ds" % s


def make_run_id(goal):
    words = re.findall(r"[a-z0-9]+", goal.lower())
    stop = {"the", "a", "an", "to", "of", "and", "in", "on", "for", "so", "that", "all", "is", "it", "with"}
    words = [w for w in words if w not in stop][:3] or ["shift"]
    return ("-".join(words)[:28].strip("-") + "-" + uuid.uuid4().hex[:4])


def git_out(repo, *args, check=True):
    proc = subprocess.run(["git", "-C", str(repo)] + list(args), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if check and proc.returncode != 0:
        raise NightshiftError("git %s failed: %s" % (" ".join(args), proc.stderr.decode("utf-8", "replace").strip()))
    return proc.stdout.decode("utf-8", "replace").strip()


def find_repo(path):
    if not shutil.which("git"):
        return None
    proc = subprocess.run(["git", "-C", str(path), "rev-parse", "--show-toplevel"], stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL)
    if proc.returncode != 0:
        return None
    top = proc.stdout.decode().strip()
    has_commit = subprocess.run(["git", "-C", top, "rev-parse", "--verify", "-q", "HEAD"], stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL).returncode == 0
    return Path(top) if has_commit else None


def pack_repo(repo, dest):
    """Bundle HEAD plus uncommitted changes to tracked files. Returns info dict."""
    head = git_out(repo, "rev-parse", "HEAD")
    snapshot = git_out(repo, "stash", "create") or head
    untracked = [l for l in git_out(repo, "ls-files", "--others", "--exclude-standard").splitlines() if l]
    ref = "refs/nightshift/base"
    git_out(repo, "update-ref", ref, snapshot)
    try:
        git_out(repo, "bundle", "create", str(dest), ref)
    finally:
        git_out(repo, "update-ref", "-d", ref, check=False)
    return {"head": head, "dirty": snapshot != head, "untracked": len(untracked), "size": os.path.getsize(str(dest))}


def collect_env(agent_kind, extra, cfg):
    """Environment for the sandbox: saved values, auto-forwarded agent credentials, --env flags."""
    env = {}
    saved = env_file_values()
    env.update(saved)
    for key in AGENT_ENV.get(agent_kind, []):
        if os.environ.get(key):
            env[key] = os.environ[key]
    for item in extra or []:
        if "=" in item:
            k, v = item.split("=", 1)
            env[k] = v
        elif item in os.environ:
            env[item] = os.environ[item]
        elif item in saved:
            pass
        else:
            raise NightshiftError("--env %s: that variable is not set in your shell" % item)
    slack = cfg.get("slack") or {}
    for cfg_key, env_key in (("webhook", "NIGHTSHIFT_SLACK_WEBHOOK"), ("bot_token", "NIGHTSHIFT_SLACK_BOT_TOKEN"),
                             ("channel", "NIGHTSHIFT_SLACK_CHANNEL")):
        value = os.environ.get(env_key) or slack.get(cfg_key)
        if value:
            env.setdefault(env_key, value)
    for key in ("NIGHTSHIFT_WEBHOOK", "NIGHTSHIFT_SLACK_API"):
        if os.environ.get(key):
            env.setdefault(key, os.environ[key])
    for k, v in env.items():
        if "\n" in v or not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", k):
            raise NightshiftError("Environment variable %s cannot be passed to the sandbox (bad name or multi-line value)" % k)
    required = AGENT_REQUIRED.get(agent_kind)
    if required and not any(env.get(k) for k in required[0]):
        raise NightshiftError("No credentials found for the '%s' agent. %s\n"
                              "You can also save it once in %s as KEY=VALUE." % (agent_kind, required[1], home() / "env"))
    return env


def ensure_image(machine, dockerfile_text, say=print):
    tag = "nightshift-sandbox:" + hashlib.sha256(dockerfile_text.encode()).hexdigest()[:12]
    rc, _, _ = machine.run("$DOCKER image inspect %s >/dev/null 2>&1" % tag, timeout=60)
    if rc == 0:
        return tag, False
    say("Building the sandbox image on %s (first time only, takes a few minutes)" % machine.name)
    rc = machine.stream("$DOCKER build -t %s - " % tag, stdin=dockerfile_text.encode())
    if rc != 0:
        raise NightshiftError("Building the sandbox image failed on machine '%s'" % machine.name)
    return tag, True


def launch(machine, goal, checks=(), criteria=(), budget="8h", max_iterations=None, max_cost=None, agent="claude",
           agent_cmd=None, model=None, image=None, setup=None, protect=(), env=(), docker_args=(), gpus=None,
           repo_dir=".", no_repo=False, iteration_timeout="45m", extra_spec=None, say=print):
    """Start a shift. Returns the registry record."""
    cfg = load_config()
    goal = (goal or "").strip()
    if not goal:
        raise NightshiftError("A goal is required (--goal or --goal-file).")
    kind = "custom" if agent_cmd else agent
    if kind not in AGENT_ENV:
        raise NightshiftError("Unknown agent '%s'. Choose from: claude, codex, gemini, or use --agent-cmd." % agent)
    sandbox_env = collect_env(kind, env, cfg)
    run_id = make_run_id(goal)

    info = check_machine(machine)
    if info.get("docker") == "missing":
        raise NightshiftError("Docker is not installed on '%s'. Install it with:\n\n    nightshift machine setup %s"
                              % (machine.name, machine.name))
    if info.get("docker") == "denied":
        raise NightshiftError("Docker is installed on '%s' but this user may not use it. Fix with:\n\n"
                              "    sudo usermod -aG docker $USER   (then log out and in again)" % machine.name)
    machine.docker = info["docker"]
    say("Machine %s is ready (%s CPUs, %s GB RAM, %s GB free disk%s)" % (
        machine.name, info.get("cpus") or "?", info["mem_gb"], info["disk_gb"],
        ", GPU: " + info["gpu"] if info.get("gpu") else ""))

    repo = None if no_repo else find_repo(repo_dir)
    spec = {
        "id": run_id, "goal": goal, "machine": machine.name, "branch": "nightshift/" + run_id,
        "checks": [{"name": c, "cmd": c} for c in checks], "criteria": list(criteria), "protect": list(protect),
        "setup": setup, "budget_seconds": parse_duration(budget), "max_iterations": max_iterations,
        "max_cost_usd": max_cost, "iteration_timeout": parse_duration(iteration_timeout),
        "agent": {"kind": kind, "model": model, "cmd": agent_cmd},
    }
    spec.update(extra_spec or {})

    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        pack = None
        if repo:
            pack = pack_repo(repo, tmp / "repo.bundle")
            note = " with your uncommitted changes" if pack["dirty"] else ""
            say("Packed %s @ %s%s (%.1f MB)" % (repo.name, pack["head"][:8], note, pack["size"] / 1e6))
            if pack["untracked"]:
                say("  note: %d untracked file(s) are not included; `git add` them if the agent needs them" % pack["untracked"])
        else:
            say("No git repository here: the agent starts from an empty workspace")

        if image:
            tag = image
        else:
            custom = repo / ".nightshift" / "Dockerfile" if repo else None
            dockerfile = (custom if custom and custom.exists() else PKG / "sandbox" / "Dockerfile").read_text()
            tag, _ = ensure_image(machine, dockerfile, say)
        say("Sandbox image ready (%s)" % tag)

        archive = tmp / "upload.tar"
        with tarfile.open(str(archive), "w") as tar:
            def add_bytes(name, data, mode=0o644):
                ti = tarfile.TarInfo(name)
                ti.size, ti.mode, ti.mtime = len(data), mode, int(time.time())
                tar.addfile(ti, io.BytesIO(data))
            add_bytes("spec.json", json.dumps(spec, indent=1).encode())
            add_bytes("runner.py", (PKG / "sandbox" / "runner.py").read_bytes())
            add_bytes(".env.upload", "".join("%s=%s\n" % kv for kv in sorted(sandbox_env.items())).encode(), 0o600)
            if pack:
                tar.add(str(tmp / "repo.bundle"), arcname="repo.bundle")

        extra = list(docker_args or [])
        if gpus:
            extra += ["--gpus", gpus]
        script = """set -e
RUN="$BASE/{id}"
if [ -e "$RUN" ]; then echo "run directory already exists" >&2; exit 1; fi
mkdir -p "$RUN/workspace"
tar -x -C "$RUN" -f -
( umask 077; mv "$RUN/.env.upload" "$BASE/{id}.env" )
RUN="$(cd "$RUN" && pwd)"
$DOCKER run -d --name nightshift-{id} --init --restart on-failure:3 --label nightshift.run={id} \\
  --env-file "$BASE/{id}.env" -v "$RUN":/nightshift -v "$RUN/workspace":/workspace -w /workspace \\
  {extra} {image} python3 /nightshift/runner.py >/dev/null
""".format(id=run_id, extra=" ".join(shlex.quote(a) for a in extra), image=shlex.quote(tag))
        with open(str(archive), "rb") as fh:
            machine.must(script, "Starting the sandbox", stdin=fh, timeout=1800)

    record = {"id": run_id, "machine": machine.name, "goal": goal, "created_at": time.time(), "image": tag,
              "repo": str(repo) if repo else None, "upstream_sha": pack["head"] if pack else None,
              "branch": spec["branch"]}
    (registry_dir() / (run_id + ".json")).write_text(json.dumps(record, indent=1))
    return record


# ----------------------------------------------------------------------------
# reading state
# ----------------------------------------------------------------------------

LIST_SCRIPT = r"""
cd "$BASE" 2>/dev/null || exit 0
echo "@@containers"
$DOCKER ps --filter label=nightshift.run --format '{{.Label "nightshift.run"}}' 2>/dev/null
for d in %s; do
  id="${d%%/}"
  [ -f "$id/spec.json" ] || continue
  echo "@@run $id"
  cat "$id/state.json" 2>/dev/null || echo '{}'
  echo
done
"""


def fetch_states(machine, run_id=None):
    """All shift states on a machine: {id: state}. Adds 'alive' and fixes up stale statuses."""
    pattern = shlex.quote(run_id) + "/" if run_id else "*/"
    rc, out, err = machine.run(LIST_SCRIPT % pattern, timeout=45)
    if rc != 0:
        raise NightshiftError("Cannot reach machine '%s': %s" % (machine.name, err.strip()[-300:]))
    alive, states, current, buf = set(), {}, None, []

    def flush():
        if current is None or current == "@containers":
            return
        try:
            st = json.loads("\n".join(buf) or "{}")
        except ValueError:
            st = {}
        st.setdefault("id", current)
        st.setdefault("status", "starting")
        st["machine"] = machine.name
        st["alive"] = current in alive
        if st["status"] not in TERMINAL and not st["alive"] and st["status"] != "starting":
            st["status"], st["reason"] = "lost", "the sandbox container is not running (try `nightshift resume`)"
        states[current] = st

    for line in out.splitlines():
        if line == "@@containers":
            current = "@containers"
        elif line.startswith("@@run "):
            flush()
            current, buf = line[6:].strip(), []
        elif current == "@containers":
            if line.strip():
                alive.add(line.strip())
        elif current:
            buf.append(line)
    flush()
    return states


def list_runs(machine_name=None):
    """States from every machine (in parallel), newest first. Unreachable machines are reported."""
    cfg = load_config()
    machines = [get_machine(machine_name, cfg)] if machine_name else all_machines(cfg)
    reg = registry_all()
    runs, errors = [], {}

    def one(m):
        try:
            return m, fetch_states(m), None
        except NightshiftError as exc:
            return m, {}, str(exc)

    with ThreadPoolExecutor(max_workers=8) as pool:
        for m, states, err in pool.map(one, machines):
            if err:
                errors[m.name] = err
                for rid, rec in reg.items():
                    if rec.get("machine") == m.name:
                        runs.append({"id": rid, "goal": rec.get("goal", ""), "machine": m.name, "status": "unreachable",
                                     "started_at": None, "created_at": rec.get("created_at")})
            for rid, st in states.items():
                st["created_at"] = (reg.get(rid) or {}).get("created_at")
                if not st.get("goal"):
                    st["goal"] = (reg.get(rid) or {}).get("goal", "")
                runs.append(st)
    runs.sort(key=lambda r: (r.get("started_at") or "", r.get("created_at") or 0), reverse=True)
    return runs, errors


def find_run(prefix=None):
    """Resolve a (possibly abbreviated or omitted) run id to (machine, id)."""
    reg = registry_all()
    if prefix is None:
        if not reg:
            raise NightshiftError("No shifts yet. Start one with `nightshift run`.")
        rid = max(reg, key=lambda r: reg[r].get("created_at", 0))
        return get_machine(reg[rid]["machine"]), rid
    matches = [r for r in reg if r == prefix] or [r for r in reg if r.startswith(prefix)]
    if len(matches) == 1:
        return get_machine(reg[matches[0]]["machine"]), matches[0]
    if len(matches) > 1:
        raise NightshiftError("'%s' matches several shifts: %s" % (prefix, ", ".join(sorted(matches))))
    runs, _ = list_runs()  # maybe a teammate started it on a shared machine
    found = [r for r in runs if r["id"] == prefix] or [r for r in runs if r["id"].startswith(prefix)]
    if len(found) == 1:
        return get_machine(found[0]["machine"]), found[0]["id"]
    raise NightshiftError("No shift matches '%s'. See `nightshift ls`." % prefix)


def get_state(machine, run_id):
    states = fetch_states(machine, run_id)
    if run_id not in states:
        raise NightshiftError("Shift %s was not found on machine '%s'" % (run_id, machine.name))
    return states[run_id]


def read_file(machine, run_id, rel, tail_bytes=None):
    """Read a file from the run directory (text). Returns '' if missing."""
    if ".." in Path(rel).parts or rel.startswith("/"):
        raise NightshiftError("bad path")
    path = '"$BASE"/%s/%s' % (shlex.quote(run_id), shlex.quote(rel))
    cmd = ("tail -c %d %s" % (int(tail_bytes), path)) if tail_bytes else ("cat %s" % path)
    rc, out, _ = machine.run("[ -f %s ] && %s" % (path, cmd), timeout=60)
    return out if rc == 0 else ""


# ----------------------------------------------------------------------------
# acting on a shift
# ----------------------------------------------------------------------------

def stop(machine, run_id):
    machine.must('touch "$BASE"/%s/STOP; $DOCKER stop -t 90 nightshift-%s >/dev/null 2>&1 || true' % (run_id, run_id),
                 "Stopping the shift", timeout=150)


def tell(machine, run_id, text):
    line = json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "text": text.strip()}) + "\n"
    machine.must('cat >> "$BASE"/%s/inbox.jsonl' % shlex.quote(run_id), "Sending the message", stdin=line.encode())


def resume(machine, run_id, add="2h"):
    req = json.dumps({"add_seconds": parse_duration(add)})
    machine.must('cat > "$BASE"/%s/RESUME && rm -f "$BASE"/%s/STOP && $DOCKER start nightshift-%s >/dev/null'
                 % (run_id, run_id, run_id), "Resuming the shift", stdin=req.encode())


def remove(machine, run_id):
    rid = shlex.quote(run_id)
    machine.must("""$DOCKER rm -f nightshift-{id} >/dev/null 2>&1 || true
if [ -d "$BASE/{id}" ]; then
  rm -rf "$BASE/{id}" 2>/dev/null || $DOCKER run --rm -v "$BASE":/b alpine rm -rf /b/{id} 2>/dev/null || sudo -n rm -rf "$BASE/{id}"
fi
rm -f "$BASE/{id}.env"
""".format(id=rid), "Removing the shift", timeout=300)
    path = registry_dir() / (run_id + ".json")
    if path.exists():
        path.unlink()


def pull(machine, run_id, repo_dir="."):
    """Fetch the shift's branch into the local repository. Returns (branch, n_commits) or raises."""
    rec = registry_load(run_id) or {}
    state = get_state(machine, run_id)
    branch = state.get("branch") or rec.get("branch") or ("nightshift/" + run_id)
    repo = find_repo(repo_dir)
    if not repo:
        raise NightshiftError("Run this inside the git repository the shift was started from "
                              "(or use `nightshift pull %s --archive out.tar.gz`)." % run_id)
    base = rec.get("upstream_sha")
    if base and subprocess.run(["git", "-C", str(repo), "cat-file", "-e", base + "^{commit}"],
                               stderr=subprocess.DEVNULL).returncode != 0:
        base = None  # a different clone: fetch full history
    rng = "%s..%s" % (base, branch) if base else branch
    git = "git -c safe.directory=* -C /workspace bundle create - %s" % shlex.quote(rng)
    image = shlex.quote(rec.get("image") or "nightshift-sandbox")
    script = """if $DOCKER ps --format '{{{{.Names}}}}' | grep -qx nightshift-{id}; then
  $DOCKER exec nightshift-{id} {git}
else
  $DOCKER run --rm -v "$BASE/{id}/workspace":/workspace {image} {git}
fi""".format(id=run_id, git=git, image=image)
    rc, data, err = machine.run(script, timeout=900, text=False)
    if rc != 0:
        if "empty bundle" in err:
            return branch, 0
        raise NightshiftError("Could not export the branch from the sandbox:\n%s" % err.strip()[-800:])
    with tempfile.NamedTemporaryFile(suffix=".bundle", delete=False) as fh:
        fh.write(data)
        bundle = fh.name
    try:
        current = git_out(repo, "rev-parse", "--abbrev-ref", "HEAD", check=False)
        if current == branch:
            raise NightshiftError("Branch %s is checked out here; switch to another branch first." % branch)
        git_out(repo, "fetch", "-q", bundle, "+refs/heads/%s:refs/heads/%s" % (branch, branch))
    finally:
        os.unlink(bundle)
    count = git_out(repo, "rev-list", "--count", "%s..%s" % (base, branch) if base else branch, check=False)
    return branch, int(count or 0)


def pull_archive(machine, run_id, dest):
    rc, data, err = machine.run('tar -C "$BASE"/%s/workspace -czf - .' % shlex.quote(run_id), timeout=900, text=False)
    if rc != 0:
        raise NightshiftError("Could not archive the workspace: %s" % err.strip()[-500:])
    Path(dest).write_bytes(data)
    return len(data)


def fetch_report(machine, run_id):
    """Download report.html; returns the local path or None if not written yet."""
    text = read_file(machine, run_id, "report.html")
    if not text.strip():
        return None
    out = home() / "reports"
    out.mkdir(exist_ok=True)
    path = out / (run_id + ".html")
    path.write_text(text, encoding="utf-8")
    return path
