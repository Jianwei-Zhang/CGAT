"""Small installed-runtime integration, not biological/native refinement acceptance."""

import json
import os
import random
import subprocess
import sys
from pathlib import Path

SERVER = Path(__file__).resolve().parents[1]


def inputs(base, *, gap=137):
    r = random.Random(704)
    random_dna = lambda n: "".join(r.choices("ACGT", k=n))
    a, b, c = random_dna(1900), random_dna(2400), random_dna(2000)
    draft = base / "draft.fa"
    draft.write_text(">z2 chromosome two\n" + a + "n" * gap + b + "\n>A1\n" + c + "\n")
    donor = base / "unplaced.fa"
    donor.write_text(">scaffold\n" + a + "G" * 101 + b + "\n")
    ref = base / "external.fa"
    ref.write_text(">different_name\n" + c + "\n")
    reads = base / "reads.fa"
    reads.write_text(">test_read\n" + c + "\n")
    return draft, donor, ref, reads


def launch(root, *args, check=True):
    env = dict(
        os.environ,
        OMP_NUM_THREADS="1",
        OPENBLAS_NUM_THREADS="1",
        PYTHONDONTWRITEBYTECODE="1",
    )
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            str(SERVER / "tools/server_run.py"),
            "-o",
            str(root),
            *map(str, args),
        ],
        cwd=root.parent,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=120,
    )
    if check and result.returncode:
        raise AssertionError(result.stdout[-3500:])
    return result


def job(base, *, mode="C", external=False, gap=137, gt="none", tt="none"):
    draft, donor, ref, reads = inputs(base, gap=gap)
    root = base / "job"
    argv = [
        "-b",
        draft,
        "--skip-self",
        "-t",
        "1",
        "--minimap-preset",
        "asm5",
        "-gt",
        gt,
        "-tt",
        tt,
    ]
    if mode == "B":
        argv.extend(["--ds", "ordinary", donor])
    else:
        argv.extend(["--hifi", reads])
    if external:
        argv.extend(["--ref", "external", ref])
    launch(root, *argv)
    return root


def load(path):
    return json.loads(path.read_bytes())
