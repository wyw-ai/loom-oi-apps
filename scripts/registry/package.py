"""Build the collection's Python apps with the public OI Registry archive writer."""
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
import argparse
import json
import re
import subprocess

import yaml

from ci.registry_pack import write_release


ROOT = Path(__file__).resolve().parents[2]
# Runtime files and explicitly indexed docs only. Never enumerate local data.
# Source paths are relative to the tracked apps tree.
FILES = {
    "build-use": ("worker.py", "builds.py"),
    "edge-use": ("worker.py", "gateway.py", "adapters.py"),
    "github-use": ("worker.py", "broker.py", "github_read.py", "register.py", "web_app.py",
                   "web_manifest.py", "requirements.txt"),
    "media-use": ("worker.py", "processors.py", "signals.py", "speakers.py", "store.py", "requirements.txt"),
    "model-use": ("worker.py", "requirements.txt", "media-use/signals.py", "media-use/store.py"),
}
# Installers and privileged host profiles are never part of the OIC worker.
PLATFORMS = {"edge-use": ("linux",)}


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT)


def read(commit, app, member, limit=None):
    path = "apps/" + (member if "/" in member else f"{app}/{member}")
    entry = git("--literal-pathspecs", "ls-tree", "-l", "-z", commit, "--", path)
    meta, _, name = entry.partition(b"\t")
    if name != path.encode() + b"\0" or not meta.startswith((b"100644 blob ", b"100755 blob ")):
        raise ValueError(f"Missing regular file {path}")
    if limit is not None and int(meta.split()[-1]) > limit:
        raise ValueError(f"Oversized documentation file {path}")
    return git("show", f"{commit}:{path}")


def relative_path(value, extensions):
    if (not isinstance(value, str) or not value or any(c in value for c in "\\:\0?#")
            or any(not p or p != p.strip() or p.endswith(".") for p in value.split("/"))
            or PurePosixPath(value).suffix not in extensions):
        raise ValueError("Expected a relative documentation path")
    return PurePosixPath(value)


def documentation(commit, app, manifest):
    """Keep indexed paths relative to this app, including in shared-file recipes."""
    docs = manifest.get("docs", {})
    if not isinstance(docs, dict):
        raise ValueError("Expected a docs declaration")
    if "index" not in docs:
        return {}
    index = relative_path(docs["index"], (".yaml", ".yml"))
    if index.parts[0] != "docs":
        raise ValueError("Expected documentation under docs/")
    raw = read(commit, app, f"{app}/{index}", 64 << 10)
    if any(isinstance(token, yaml.tokens.AliasToken) for token in yaml.scan(raw)):
        raise ValueError("Documentation index cannot contain YAML aliases")
    files = {str(index): (raw, 0o644)}
    contents = yaml.safe_load(raw.decode("utf-8"))
    entries = contents.get("documents") if isinstance(contents, dict) else None
    if not isinstance(entries, list) or not 1 <= len(entries) <= 64:
        raise ValueError("Expected 1 to 64 documents")
    remaining = 256 << 10
    for entry in entries:
        member = entry.get("file") if isinstance(entry, dict) else None
        path = index.parent / relative_path(member, (".md", ".txt"))
        data = read(commit, app, f"{app}/{path}", min(remaining, 64 << 10))
        if not data.decode("utf-8").strip() or b"\0" in data:
            raise ValueError(f"Expected UTF-8 text in {path}")
        remaining -= len(data)
        files[str(path)] = data, 0o644
    return files


def build(out, commit, run):
    if not re.fullmatch("[0-9a-f]{40}", commit) or git("rev-parse", "HEAD").decode().strip() != commit:
        raise ValueError("Checkout does not match triggering commit")
    if not 0 < run < 10**12:
        raise ValueError("Invalid run number")
    date = datetime.fromtimestamp(int(git("show", "-s", "--format=%ct", commit)), timezone(timedelta(hours=8)))
    version = f"{date.year}.{100 * date.month + date.day}.{1000 + 100 * run}"
    out.mkdir(parents=True, exist_ok=True)
    if any(out.iterdir()):
        raise ValueError("Expected an empty output directory")
    entries = []
    for name, paths in FILES.items():
        doc = json.loads(read(commit, name, "app.yaml"))
        platforms = PLATFORMS.get(name, ("linux", "windows"))
        interpreter = "python3" if platforms == ("linux",) else "python"
        if (doc["app"]["code"] != name or "service" in doc
                or doc["runtime"]["command"] != [interpreter, "-B", "worker.py"]):
            raise ValueError(f"Unexpected descriptor for {name}")
        files = documentation(commit, name, doc)
        for path in paths:
            data = read(commit, name, path)
            if path.endswith(".py"):
                compile(data, path, "exec")
            filename = Path(path).name
            if filename in files:
                raise ValueError(f"Duplicate package path {filename}")
            files[filename] = data, 0o644
        for platform in platforms:
            doc["app"].update(version=version, platform=platform, arch="amd64")
            doc["runtime"]["command"][0] = "python3" if platform == "linux" else "python"
            files["app.yaml"] = (json.dumps(doc, ensure_ascii=False, indent=2) + "\n").encode(), 0o644
            attrs = {"capabilities": doc.get("metadata", {}).get("capabilities", [])}
            entries.append(write_release(out, commit, version, platform, name, files, attrs, repo="loom-oi-apps"))
    (out / "manifest.json").write_text(json.dumps(dict(schema=1, releases=entries)), encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--run", required=True, type=int)
    build(**vars(parser.parse_args()))
