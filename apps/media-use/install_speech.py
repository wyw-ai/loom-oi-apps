"""Operator-only setup for 64-bit CPython 3.14 on Windows. Never called by OIC."""

import argparse
import hashlib
import importlib.metadata
import io
import json
import os
import platform
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
from pathlib import Path

from speakers import CAMPPLUS, SEGMENTATION

WHEELS = {
    "numpy-2.5.5-cp314-cp314-win_amd64.whl":
        "20145b11776d2f7570cd61351b156a51d3a341822282095baa819d87272bc710",
    "sherpa_onnx_core-2.0.4-py3-none-win_amd64.whl":
        "c4ae7a06bedc35b52f1278c2dbddd5d33758ae0573a11357bcf87577c8502574",
    "sherpa_onnx-2.0.4-cp314-cp314-win_amd64.whl":
        "750c9ebaddfb3de27e27dd78385d8a0dea9f8c333f4678e8aa05f959150983f5",
}
RELEASE = "https://github.com/k2-fsa/sherpa-onnx/releases/download/"
SPEAKER = "speaker-recongition-models/3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx"
SEG = "speaker-segmentation-models/sherpa-onnx-pyannote-segmentation-3-0.tar.bz2"
SEG_SHA = "24615ee884c897d9d2ba09bb4d30da6bb1b15e685065962db5b02e76e4996488"


def fetch(url, limit=32_000_000):
    with urllib.request.urlopen(url, timeout=45) as response:
        if not response.url.startswith("https://"):
            raise SystemExit("HTTPS required")
        data = response.read(limit + 1)
    if len(data) > limit:
        raise SystemExit("Oversized package")
    return data


def verify(data, sha):
    if hashlib.sha256(data).hexdigest() != sha:
        raise SystemExit("Unexpected digest, refusing installation")
    return data


def write_once(path, data):
    if path.exists():
        if path.read_bytes() != data:
            raise SystemExit(f"Refusing to replace {path}")
    else:
        with path.open("xb") as f:
            f.write(data)


def install(models, work):
    wheels = []
    for wheel, sha in WHEELS.items():
        name, version, *_ = wheel.split("-")
        try:
            current = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            current = None
        if current == version:
            continue
        if current:
            raise SystemExit(f"Refusing to replace {name} {current}")
        files = json.loads(fetch(f"https://pypi.org/pypi/{name}/{version}/json"))["urls"]
        url = next(f["url"] for f in files if f["filename"] == wheel)
        if not url.startswith("https://files.pythonhosted.org/"):
            raise SystemExit("Unexpected wheel host")
        path = work / wheel
        path.write_bytes(verify(fetch(url), sha))
        wheels.append(str(path))
    if wheels:
        # Use CPython's bundled pip without installing another pip in the venv.
        pip = (
            "import sys,ensurepip,runpy;from pathlib import Path;"
            "sys.path.insert(0,str(next((Path(ensurepip.__file__).parent/'_bundled').glob('pip-*.whl'))));"
            "runpy.run_module('pip',run_name='__main__')"
        )
        subprocess.run(
            [sys.executable, "-IB", "-c", pip, "--isolated", "--disable-pip-version-check",
             "--no-cache-dir", "--require-virtualenv", "install", "--no-compile", "--no-deps",
             "--no-index", *wheels],
            env={**os.environ, "TEMP": str(work), "TMP": str(work)},
            check=True,
        )
    main, seg = models / "campplus.onnx", models / "segmentation.onnx"
    write_once(main, verify(main.read_bytes() if main.exists() else fetch(RELEASE + SPEAKER), CAMPPLUS))
    notice = models / "LICENSE.segmentation.txt"
    if not seg.exists() or not notice.exists():
        archive = verify(fetch(RELEASE + SEG), SEG_SHA)
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:bz2") as bundle:
            base = "sherpa-onnx-pyannote-segmentation-3-0/"
            data = bundle.extractfile(base + "model.onnx").read()
            write_once(notice, bundle.extractfile(base + "LICENSE").read())
            write_once(seg, verify(data, SEGMENTATION))
    verify(seg.read_bytes(), SEGMENTATION)
    print(json.dumps(dict(speaker_backend="campplus", speaker_model=str(main), segmentation_model=str(seg))))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--models", type=Path, required=True)
    args = cli.parse_args()
    if (sys.prefix == sys.base_prefix or sys.version_info[:2] != (3, 14)
            or sys.platform != "win32" or platform.machine() != "AMD64"
            or sys.implementation.name != "cpython" or sys.maxsize <= 2**32):
        cli.error("use a 64-bit Windows AMD64 CPython 3.14 virtual environment")
    folder = args.models.resolve()
    folder.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        install(folder, Path(tmp))
