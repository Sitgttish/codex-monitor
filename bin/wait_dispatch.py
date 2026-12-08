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
    parser.add_argument("--timeout", type=float, default=3600, help="Execution timeout seconds after approval (0 for immediate check)")
    parser.add_argument(
        "--approval-timeout",
        type=float,
        default=None,
        help="Optional timeout seconds while pending_approval (default: unbounded unless --timeout=0)",
    )
    parser.add_argument("--poll", type=float, default=1.0)
    args = parser.parse_args()
    if (
        not math.isfinite(args.timeout)
        or not math.isfinite(args.poll)
        or args.timeout < 0
        or args.poll <= 0
        or (args.approval_timeout is not None and (not math.isfinite(args.approval_timeout) or args.approval_timeout < 0))
    ):
        parser.error("--timeout and --approval-timeout must be finite and nonnegative, --poll finite and positive")
    runner = Runner(Store())
    approval_deadline = (
        time.monotonic() + args.approval_timeout
        if args.approval_timeout is not None
        else (time.monotonic() if args.timeout == 0 else None)
    )
    exec_deadline = None
    transient_retries = 0
    while True:
        try:
            rec = runner.reconcile(args.dispatch_id)
            transient_retries = 0
        except (KeyError, ValueError) as exc:
            # Brief retry window if the user just switched providers on the approval card.
            if transient_retries < 5 and args.timeout > 0:
                transient_retries += 1
                time.sleep(0.05)
                continue
            rec = dict(dispatch_id=args.dispatch_id, status="not_found", error_message=str(exc))
            code = 2
            break
        if rec["status"] in TERMINAL:
            code = 0
            break
        now = time.monotonic()
        if rec["status"] == "pending_approval":
            if approval_deadline is not None:
                remaining = approval_deadline - now
                if remaining <= 0:
                    code = 124
                    break
                sleep_for = min(args.poll, remaining)
            else:
                sleep_for = args.poll
        else:
            if exec_deadline is None:
                exec_deadline = now + args.timeout
            remaining = exec_deadline - now
            if remaining <= 0:
                code = 124
                break
            sleep_for = min(args.poll, remaining)
        time.sleep(sleep_for)
    fields = (
        "dispatch_id provider status thread_id model resolved_model exit_code output_file events_file reject_reason error_message failure_reason".split()
    )
    print(json.dumps(pick(rec, fields), ensure_ascii=False))
    return code


if __name__ == "__main__":
    sys.exit(main())
