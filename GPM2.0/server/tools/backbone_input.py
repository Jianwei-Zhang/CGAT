"""Stream canonical chromosome-only DNA; no selection, renaming or donor inference."""

import gzip
import hashlib
import re
from pathlib import Path

NAME = re.compile(rb"[a-zA-Z0-9][A-Za-z0-9._-]{0,119}\Z")
RESERVED = re.compile(rb"(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)", re.I)
DNA = re.compile(rb"[ACGTRYSWKMBDHVN]+\Z")


def scan(path: Path, output=None, *, comparison=False):
    """Return ordered record facts; writing canonical FASTA is optional."""
    rows, seen = [], set()
    name, digest, length, informative, tail = None, None, 0, False, b""

    def finish():
        if not length or (not informative and not comparison):
            raise ValueError(f"Backbone {name}: empty or all-N chromosome")
        if output and tail:
            output.write(tail + b"\n")
        rows.append(dict(id=name, length=length, sha256=digest.hexdigest()))

    opener = gzip.open if path.suffix.lower() == ".gz" else open
    with opener(path, "rb") as stream:
        start = True
        while raw := stream.readline(1 << 20):
            header = start and raw.startswith(b">")
            start = raw.endswith(b"\n")
            if header:
                if not start and len(raw) == 1 << 20:
                    raise ValueError("Backbone header exceeds 1 MiB")
                if name is not None:
                    finish()
                tokens = raw[1:].split(None, 1)
                token = tokens[0] if tokens else b""
                if (
                    not NAME.fullmatch(token)
                    or token.endswith(b".")
                    or RESERVED.match(token)
                ):
                    raise ValueError(f"Unsafe backbone chromosome ID: {token!r}")
                name = token.decode("ascii")
                if name.lower() in seen:
                    raise ValueError(f"Duplicate backbone chromosome ID: {name}")
                seen.add(name.lower())
                digest, length, informative, tail = hashlib.sha256(), 0, False, b""
                if output:
                    output.write(b">" + token + b"\n")
            else:
                seq = raw.rstrip(b"\r\n").upper()
                if not seq:
                    continue
                if name is None or not DNA.fullmatch(seq):
                    raise ValueError(
                        "Invalid backbone FASTA: expected DNA after a valid header"
                    )
                digest.update(seq)
                length += len(seq)
                informative |= seq.count(b"N") != len(seq)
                if output:
                    data = tail + seq
                    stop = len(data) // 80 * 80
                    output.writelines(
                        data[i : i + 80] + b"\n" for i in range(0, stop, 80)
                    )
                    tail = data[stop:]
    if name is None:
        raise ValueError("Empty backbone FASTA")
    finish()
    return rows
