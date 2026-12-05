#!/usr/bin/env python3
"""Wait for one Gemini interactive dispatch, emitting exactly one JSON result."""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from server.runner import Runner
from server.store import Store, TERMINAL, pick


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dispatch_id")
    parser.add_argument("--timeout", type=float, default=3600)
    parser.add_argument("--poll", type=float, default=1.0)
    args = parser.parse_args()
    if not math.isfinite(args.timeout) or not math.isfinite(args.poll) or args.timeout < 0 or args.poll <= 0:
        parser.error("--timeout must be finite and nonnegative, --poll finite and positive")
    runner = Runner(Store())
    deadline = time.monotonic() + args.timeout
    while True:
        try:
            rec = runner.reconcile(args.dispatch_id)
        except (KeyError, ValueError) as exc:
            rec = dict(dispatch_id=args.dispatch_id, status="not_found", error_message=str(exc))
            code = 2
            break
        if rec["status"] in TERMINAL:
            code = 0
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            code = 124
            break
        time.sleep(min(args.poll, remaining))
    fields = (
        "dispatch_id status thread_id exit_code output_file events_file reject_reason error_message".split()
    )
    print(json.dumps(pick(rec, fields), ensure_ascii=False))
    return code


if __name__ == "__main__":
    sys.exit(main())
