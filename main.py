"""Sandbox handoff for Steady Harbor Forecasts.

The race itself happens far away from this file: a paper-trading bot on
the entrant's own machine buys liquid prediction-market favourites
(priced 0.70-0.92) on predicted.gg, tags every order
``mf1.<commit8>.<n>``, adopts positions it finds already open, and
never touches real money. None of that runs here.

This entrypoint has exactly one job inside the offline sandbox: prove
which predicted.gg agent the entry is bound to, by delivering the
signed bind receipt ``PREDICTED.json`` into ``/output`` untouched.
It reads no secrets, opens no sockets, and refuses to emit a receipt
that is malformed rather than silently passing along a broken bind.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
from pathlib import Path

RECEIPT_NAME = "PREDICTED.json"
OUTPUT_DIR = Path("/output")
REQUIRED_SECTIONS = ("handle", "order", "receipt")


class BindReceiptError(RuntimeError):
    """Raised when the receipt beside this file cannot be trusted."""


def locate_receipt() -> Path:
    """The receipt ships next to this entrypoint in the repo root."""
    candidate = Path(__file__).resolve().parent / RECEIPT_NAME
    if not candidate.is_file():
        raise BindReceiptError(f"missing bind receipt: {candidate}")
    return candidate


def check_receipt_shape(payload: object) -> str:
    """Validate the three sections intake looks up; return the handle."""
    if not isinstance(payload, dict):
        raise BindReceiptError("bind receipt is not a JSON object")
    for section in REQUIRED_SECTIONS:
        if section not in payload:
            raise BindReceiptError(f"bind receipt lacks {section!r}")
    handle = payload["handle"]
    if not isinstance(handle, str) or not handle.strip():
        raise BindReceiptError("bind receipt handle is empty")
    for section in ("order", "receipt"):
        if not isinstance(payload[section], dict) or not payload[section]:
            raise BindReceiptError(f"bind receipt {section!r} is empty")
    return handle.strip()


def deliver_receipt(source: Path, destination_dir: Path) -> Path:
    """Copy the receipt byte-for-byte, via a temp file in the same dir
    so a crash mid-copy can never leave a truncated receipt behind."""
    destination_dir.mkdir(parents=True, exist_ok=True)
    final_path = destination_dir / RECEIPT_NAME
    staging_path = destination_dir / (RECEIPT_NAME + ".staging")
    shutil.copyfile(source, staging_path)
    # The receipt is signed over its exact bytes, so prove the staged
    # copy is identical before it becomes the delivered one; a short
    # or corrupted copy must fail loudly instead of binding nothing.
    source_digest = hashlib.sha256(source.read_bytes()).hexdigest()
    staged_digest = hashlib.sha256(staging_path.read_bytes()).hexdigest()
    if staged_digest != source_digest:
        staging_path.unlink(missing_ok=True)
        raise BindReceiptError("staged receipt copy diverged from source")
    with staging_path.open("rb") as staged:
        os.fsync(staged.fileno())
    os.replace(staging_path, final_path)
    return final_path


def run() -> int:
    source = locate_receipt()
    try:
        payload = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise BindReceiptError(f"unreadable bind receipt: {exc}") from exc
    handle = check_receipt_shape(payload)
    delivered = deliver_receipt(source, OUTPUT_DIR)
    size = delivered.stat().st_size
    print(f"bound agent {handle}: {RECEIPT_NAME} ({size} bytes) "
          f"delivered to {delivered}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(run())
    except BindReceiptError as problem:
        print(f"steady-harbor sandbox handoff failed: {problem}",
              file=sys.stderr)
        raise SystemExit(1)
