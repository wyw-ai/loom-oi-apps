"""One OIC worker owns the state directory and its bounded set of builds."""
import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import signal
import subprocess
import threading
import time

CHUNK = 192 * 1024
TAIL = 64 * 1024
ACTIONS = ("capabilities", "build", "status", "cancel", "logs", "read_artifact")
IDENTIFIER = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}")
TOOLS = {"node": "node", "npm": "npm", "rust": "rustc", "cargo": "cargo",
         "git": "git", "python": "python", "go": "go", "docker": "docker",
         "nsis": "makensis", "java": "java", "dotnet": "dotnet"}


class Rejected(Exception):
    pass


def require(ok, code="INVALID_INPUT"):
    if not ok:
        raise Rejected(code)


def validate_recipe(recipe):
    require(isinstance(recipe, dict) and set(recipe) <= {
        "repository", "checkout", "refs", "command", "outputs", "env", "timeout_seconds", "fetch", "versioned"})
    require(type(recipe.get("versioned", False)) is bool)
    require(isinstance(recipe["repository"], str) and 0 < len(recipe["repository"]) <= 256)
    require(Path(recipe["checkout"]).is_absolute() and Path(recipe["checkout"]).is_dir())
    for key in ("refs", "command", "outputs"):
        require(isinstance(recipe[key], list) and recipe[key] and
                all(isinstance(v, str) and v and "\0" not in v for v in recipe[key]))
    require(all(ref.startswith("refs/") and subprocess.run(
        ["git", "check-ref-format", ref], capture_output=True).returncode == 0 for ref in recipe["refs"]))
    if "fetch" in recipe:
        fetch = recipe["fetch"]
        require(isinstance(fetch, dict) and set(fetch) <= {"remote", "timeout_seconds"})
        remote = fetch.get("remote")
        require(isinstance(remote, str) and IDENTIFIER.fullmatch(remote))
        timeout = fetch.get("timeout_seconds", 90)
        require(type(timeout) is int and 1 <= timeout <= 300)
        prefix = f"refs/remotes/{remote}/"
        require(all(ref.startswith(prefix) and ref != prefix + "HEAD" for ref in recipe["refs"]))
        check_remote(recipe["checkout"], remote)
    require(len(recipe["outputs"]) <= 64)
    names = set()
    for output in recipe["outputs"]:
        path = Path(output)
        require(not path.anchor and ".." not in path.parts and ":" not in output
                and IDENTIFIER.fullmatch(path.name) and path.name.casefold() not in names)
        names.add(path.name.casefold())
    env = recipe.get("env", {})
    if recipe.get("versioned"):
        require(isinstance(env, dict) and not any(str(k).upper() == "LOOM_BUILD_VERSION" for k in env))
    require(isinstance(env, dict) and all(isinstance(k, str) and isinstance(v, str) and k
            and "=" not in k and "\0" not in k + v for k, v in env.items()))
    timeout = recipe.get("timeout_seconds", 3600)
    require(type(timeout) is int and 1 <= timeout <= 86400)


def claim(directory):
    """Do not let a second worker mistake live builds for interrupted builds."""
    stream = (directory / "worker.lock").open("a+b")
    try:
        if os.name == "nt":
            import msvcrt
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return stream
    except OSError:
        stream.close()
        raise


def save(folder, job):
    tmp = folder / "job.tmp"
    tmp.write_text(json.dumps(job, ensure_ascii=False), encoding="utf8")
    tmp.replace(folder / "job.json")


def git(checkout, *args, timeout=90):
    return subprocess.run(["git", "--no-replace-objects", "-C", checkout, *args], timeout=timeout,
                          stdin=subprocess.DEVNULL, capture_output=True)


def remove_tree(checkout, tree):
    if tree.exists():
        require(git(checkout, "worktree", "remove", "--force", tree).returncode == 0,
                "WORKTREE_CLEANUP_FAILED")


def check_source(tree, commit):
    require(git(tree, "rev-parse", "HEAD").stdout.strip() == commit.encode()
            and git(tree, "diff", "--ignore-cr-at-eol", "--quiet", commit, "--").returncode == 0,
            "SOURCE_CHANGED")


def stop_tree(process):
    if os.name == "nt":
        subprocess.run([os.path.join(os.environ["SystemRoot"], "System32", "taskkill.exe"),
                        "/PID", str(process.pid), "/T", "/F"], capture_output=True, timeout=15)
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    if process.poll() is None:
        process.kill()


def command_env(command, overrides):
    env = dict(os.environ)
    if os.name == "nt" and Path(command[0]).name.casefold() in ("powershell", "powershell.exe"):
        # Windows PowerShell 5 can import incompatible built-ins from its parent pwsh 7.
        # Keep user/site modules and an explicit recipe path, including its key casing.
        inherited = env.pop("PSMODULEPATH", "")
        if inherited and not any(k.upper() == "PSMODULEPATH" for k in overrides):
            paths = []
            for item in inherited.split(os.pathsep):
                path = Path(item)
                if (path.name.casefold() == "modules" and path.is_absolute() and len(path.drive) == 2
                        and (path.parent / "pwsh.exe").is_file()):
                    continue
                paths.append(item)
            if paths:
                env["PSMODULEPATH"] = os.pathsep.join(paths)
    env.update(overrides)
    return env


def run_command(command, cwd, env, output, cancelled, timeout, timeout_code):
    with subprocess.Popen(
            command, cwd=cwd, env=command_env(command, env),
            stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
            start_new_session=os.name != "nt") as process:
        end = time.monotonic() + timeout
        while process.poll() is None:
            if cancelled.wait(.1) or time.monotonic() >= end:
                stop_tree(process)
                raise Rejected(timeout_code)
        return process.returncode


def check_remote(checkout, remote):
    # A missing remote would otherwise be interpreted by Git as a filesystem path.
    url = git(checkout, "config", "--local", "--get-all", f"remote.{remote}.url")
    require(url.returncode == 0 and url.stdout.strip()
            and git(checkout, "remote", "get-url", "--", remote).returncode == 0, "FETCH_REMOTE_MISSING")


def refresh(recipe, cancelled):
    checkout, fetch = recipe["checkout"], recipe["fetch"]
    remote = fetch["remote"]
    check_remote(checkout, remote)
    specs = []
    for ref in recipe["refs"]:
        # Updating a symbolic tracking ref could mutate a different branch.
        require(git(checkout, "symbolic-ref", "-q", ref).returncode == 1, "FETCH_REF_INVALID")
        branch = ref.removeprefix(f"refs/remotes/{remote}/")
        specs.append(f"+refs/heads/{branch}:{ref}")
    # Explicit refspecs and an empty refmap override remote.*.fetch. Never expose
    # transport diagnostics (which may include private URLs) as build logs.
    command = ["git", "--no-replace-objects", "fetch", "--atomic", "--no-tags", "--no-prune",
               "--no-recurse-submodules", "--no-write-fetch-head", "--refmap=",
               "--no-auto-maintenance", "--", remote, *specs]
    env = {"GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}
    require(not cancelled.is_set(), "CANCELLED")
    code = run_command(command, checkout, env, subprocess.DEVNULL, cancelled,
                       fetch.get("timeout_seconds", 90), "FETCH_TIMEOUT")
    require(code == 0, "FETCH_FAILED")


def execute(recipe, tree, log, cancelled):
    with log.open("wb") as output:
        code = run_command(recipe["command"], tree, recipe.get("env", {}), output, cancelled,
                           recipe.get("timeout_seconds", 3600), "BUILD_TIMEOUT")
        require(code == 0, f"COMMAND_EXIT_{code}")


def copy_outputs(recipe, tree, folder, cancelled):
    artifacts = []
    for output in recipe["outputs"]:
        path = tree / output
        require(path.is_file() and path.resolve() == path and path.stat().st_nlink == 1,
                "INVALID_OUTPUT")
        digest = hashlib.sha256()
        with path.open("rb") as source, (folder / path.name).open("xb") as target:
            while chunk := source.read(1 << 20):
                require(not cancelled.is_set(), "CANCELLED")
                digest.update(chunk)
                target.write(chunk)
            require(target.tell() > 0, "EMPTY_OUTPUT")
            artifacts.append(dict(name=path.name, size=target.tell(), sha256=digest.hexdigest()))
    return artifacts


class Builder:
    def __init__(self, config):
        self.root = Path(config["state_dir"])
        self.capacity = config.get("capacity", 1)
        self.enabled = config.get("enabled", True)
        self.recipes = config["recipes"]
        require(self.root.is_absolute() and type(self.enabled) is bool)
        require(type(self.capacity) is int and 1 <= self.capacity <= 32)
        require(isinstance(self.recipes, dict) and 0 < len(self.recipes) <= 128)
        for name, recipe in self.recipes.items():
            require(IDENTIFIER.fullmatch(name))
            validate_recipe(recipe)
        self.root.mkdir(parents=True, exist_ok=True)
        self.root = self.root.resolve()
        self.lock = claim(self.root)
        self.guard = threading.Lock()
        self.pool = ThreadPoolExecutor(max_workers=self.capacity)
        self.active = {}
        self.source_locks = {Path(r["checkout"]).resolve(): threading.Lock() for r in self.recipes.values()}

    def close(self):
        with self.guard:
            for event in self.active.values():
                event.set()
        self.pool.shutdown(wait=True)
        self.lock.close()

    def capabilities(self):
        machine = platform.machine().lower()
        arch = {"x86_64": "amd64", "aarch64": "arm64"}.get(machine, machine)
        tools = sorted(k for k, command in TOOLS.items() if shutil.which(command))
        return dict(platform=platform.system().lower() + "/" + arch, tools=tools,
                    recipes=sorted(self.recipes), busy=len(self.active),
                    capacity=self.capacity, enabled=self.enabled)

    def invoke(self, action, args, context):
        require(isinstance(context, dict), "ACCESS_DENIED")
        principal = [context.get(k) for k in ("ois_instance_id", "instance_ref", "access_identity")]
        require(all(isinstance(v, str) and v for v in principal)
                and "anonymous" not in principal[-1].split(":"), "ACCESS_DENIED")
        require(action in ACTIONS and isinstance(args, dict))
        if action == "capabilities":
            require(not args)
            with self.guard:
                return self.capabilities()
        job_id = args.get("job_id")
        require(isinstance(job_id, str) and IDENTIFIER.fullmatch(job_id))
        key = hashlib.sha256(json.dumps([*principal, job_id]).encode()).hexdigest()
        folder = self.root / key
        with self.guard:
            record = folder / "job.json"
            job = json.loads(record.read_text(encoding="utf8")) if record.exists() else None
            if job and job["state"] in ("running", "queued") and folder not in self.active:
                # A process restart never replays a command, even if it made an output.
                job.update(state="failed", error="WORKER_INTERRUPTED")
                save(folder, job)
            if action == "build":
                return self.build(folder, job, args)
            require(job is not None, "JOB_NOT_FOUND")
            if action == "read_artifact":
                return self.read_artifact(folder, job, args)
            require(set(args) == {"job_id"})
            if action == "logs":
                log = folder / "build.log"
                if not log.exists():
                    return dict(text="")
                with log.open("rb") as stream:
                    stream.seek(max(0, os.fstat(stream.fileno()).st_size - TAIL))
                    return dict(text=stream.read(TAIL).decode(errors="replace"))
            if action == "cancel" and folder in self.active:
                self.active[folder].set()
            return job

    def build(self, folder, job, args):
        require(set(args) - {"version"} == {"job_id", "repository", "recipe", "commit"}
                and all(isinstance(v, str) for v in args.values())
                and re.fullmatch("[0-9a-f]{40}", args["commit"]))
        if "version" in args:
            require(re.fullmatch(r"(?:0|[1-9][0-9]{0,14})(?:\.(?:0|[1-9][0-9]{0,14})){2}", args["version"]))
        if job:
            require(job.get("version") == args.get("version")
                    and all(job.get(k) == v for k, v in args.items()), "JOB_CONFLICT")
            return job
        recipe = self.recipes.get(args["recipe"])
        require(self.enabled, "NODE_DISABLED")
        require(recipe and recipe["repository"] == args["repository"], "RECIPE_DENIED")
        require(recipe.get("versioned", False) == ("version" in args), "VERSION_MISMATCH")
        if "version" in args:
            recipe = dict(recipe, env=dict(recipe.get("env", {}), LOOM_BUILD_VERSION=args["version"]))
        require(len(self.active) < self.capacity, "NODE_BUSY")
        folder.mkdir(exist_ok=True)
        job = dict(args, state="queued", artifacts=[])
        save(folder, job)
        cancelled = self.active[folder] = threading.Event()
        self.pool.submit(self.run, folder, job.copy(), recipe, cancelled)
        return job

    def run(self, folder, job, recipe, cancelled):
        checkout = recipe["checkout"]
        tree = folder / "src"
        error = None
        artifacts = []
        try:
            with self.guard:
                job.update(state="running")
                save(folder, job)
            commit = job["commit"]
            with self.source_locks[Path(checkout).resolve()]:
                require(not cancelled.is_set(), "CANCELLED")
                if "fetch" in recipe:
                    refresh(recipe, cancelled)
                require(any(git(checkout, "rev-parse", "--verify", ref + "^{commit}").stdout.strip()
                            == commit.encode() for ref in recipe["refs"]), "COMMIT_DENIED")
            require(not cancelled.is_set(), "CANCELLED")
            require(git(checkout, "worktree", "add", "--detach", tree, commit).returncode == 0,
                    "CHECKOUT_FAILED")
            check_source(tree, commit)
            require(not any((tree / p).exists() for p in recipe["outputs"]), "OUTPUT_ALREADY_PRESENT")
            require(not cancelled.is_set(), "CANCELLED")
            execute(recipe, tree, folder / "build.log", cancelled)
            check_source(tree, commit)
            target = folder / "out"
            target.mkdir()
            artifacts = copy_outputs(recipe, tree, target, cancelled)
        except Rejected as exc:
            error = str(exc)
        except (OSError, subprocess.SubprocessError):
            error = "BUILD_IO_ERROR"
        except Exception:
            error = "BUILD_FAILED"
        finally:
            try:
                remove_tree(checkout, tree)
            except (Rejected, OSError, subprocess.SubprocessError):
                error = error or "WORKTREE_CLEANUP_FAILED"
            with self.guard:
                self.active.pop(folder)
                if cancelled.is_set():
                    job.update(state="cancelled")
                elif error:
                    job.update(state="failed", error=error)
                else:
                    job.update(state="succeeded", artifacts=artifacts)
                save(folder, job)

    @staticmethod
    def read_artifact(folder, job, args):
        require(set(args) <= {"job_id", "name", "offset", "limit"})
        artifact = next((item for item in job["artifacts"] if item["name"] == args.get("name")), None)
        require(job["state"] == "succeeded" and artifact, "ARTIFACT_NOT_FOUND")
        offset, limit = args.get("offset", 0), args.get("limit", CHUNK)
        require(type(offset) is int and 0 <= offset <= artifact["size"]
                and type(limit) is int and 1 <= limit <= CHUNK)
        with (folder / "out" / artifact["name"]).open("rb") as stream:
            stream.seek(offset)
            return dict(data=base64.b64encode(stream.read(limit)).decode("ascii"))
