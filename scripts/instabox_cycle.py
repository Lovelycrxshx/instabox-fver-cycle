#!/usr/bin/env python3
"""Cycle an Instabox sandbox before maxRunMinutes, pause, then resume."""

import base64
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

API_URL = os.environ.get("INSTABOX_API_URL", "https://api.instabox.sh").rstrip("/")
API_KEY = os.environ.get("INSTABOX_API_KEY", "").strip()
MACHINE_ID = os.environ.get("INSTABOX_MACHINE_ID", "m_agrd3cme5y37b4k37uvi2rooeu").strip()
RUN_MINUTES = int(os.environ.get("RUN_MINUTES", "390"))
PAUSE_MINUTES = int(os.environ.get("PAUSE_MINUTES", "15"))
SAFETY_MARGIN_MIN = int(os.environ.get("SAFETY_MARGIN_MIN", "10"))
ACTION = os.environ.get("CYCLE_ACTION", "auto").strip().lower()

TRANSITION_STATES = {"creating", "starting", "stopping", "suspending", "resuming"}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


OPENER = urllib.request.build_opener(NoRedirect)


def now_utc():
    return datetime.now(timezone.utc)


def fmt_iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(val):
    if not val:
        return None
    try:
        return datetime.fromisoformat(val.replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None


def idempotency_key():
    return "ik_" + base64.b32encode(os.urandom(20)).decode().rstrip("=").lower()


def api(method, path, body=None, idempotent=False, timeout=30):
    headers = {
        "Accept": "application/json",
        "User-Agent": "instabox-cycle/1.1",
        "X-API-Key": API_KEY,
    }
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if idempotent:
        headers["Idempotency-Key"] = idempotency_key()
    req = urllib.request.Request(API_URL + path, data=data, method=method, headers=headers)
    try:
        with OPENER.open(req, timeout=timeout) as resp:
            raw = resp.read(4 << 20)
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as e:
        raw = e.read(64 << 10).decode("utf-8", errors="replace")
        raise RuntimeError(f"{method} {path} -> HTTP {e.code}: {raw}") from None


def wait_operation(op, max_wait=180):
    if not isinstance(op, dict) or not op.get("id"):
        return op
    deadline = time.monotonic() + max_wait
    while op.get("state") not in ("succeeded", "failed"):
        left = int(deadline - time.monotonic())
        if left <= 0:
            raise RuntimeError(f"Operation {op.get('id')} timed out in state {op.get('state')}")
        poll = max(1, min(25, left))
        op = api("GET", f"/v1/operations/{urllib.parse.quote(op['id'])}?wait={poll}s", timeout=poll + 15)
    if op.get("state") == "failed":
        raise RuntimeError(f"Operation {op.get('id')} failed: {op.get('error')}")
    return op


def set_cycle_metadata(machine, started_at=None, paused_at=None):
    meta = {str(k): str(v) for k, v in (machine.get("metadata") or {}).items() if v is not None}
    if started_at is not None:
        meta["cycle_started_at"] = started_at
    if paused_at is not None:
        meta["cycle_paused_at"] = paused_at
    return api("PATCH", f"/v1/machines/{urllib.parse.quote(MACHINE_ID)}", {"metadata": meta}, idempotent=True)


def get_machine():
    return api("GET", f"/v1/machines/{urllib.parse.quote(MACHINE_ID)}")


def effective_run_minutes(machine):
    max_run = machine.get("maxRunMinutes")
    if isinstance(max_run, int) and max_run > 0:
        cap = max(15, max_run - SAFETY_MARGIN_MIN)
        return min(RUN_MINUTES, cap), max_run
    return RUN_MINUTES, max_run


def main():
    if not API_KEY:
        print("ERROR: INSTABOX_API_KEY is not set", file=sys.stderr)
        return 1
    if not MACHINE_ID:
        print("ERROR: INSTABOX_MACHINE_ID is not set", file=sys.stderr)
        return 1

    m = get_machine()
    state = (m.get("state") or "").lower()
    if state in TRANSITION_STATES and m.get("operationId"):
        print(f"Waiting for in-progress operation {m['operationId']} (state={state})...")
        wait_operation({"id": m["operationId"], "state": "running"})
        m = get_machine()
        state = (m.get("state") or "").lower()

    meta = m.get("metadata") or {}
    now = now_utc()
    run_started = parse_iso(m.get("runStartedAt", "")) or parse_iso(meta.get("cycle_started_at", ""))
    paused_at = parse_iso(meta.get("cycle_paused_at", ""))
    cooldown_until = parse_iso(m.get("cooldownUntil", ""))
    target_run_min, max_run = effective_run_minutes(m)

    run_started_str = m.get("runStartedAt") or "-"
    paused_at_str = meta.get("cycle_paused_at") or "-"
    cooldown_str = m.get("cooldownUntil") or "-"
    print(
        f"[{fmt_iso(now)}] machine={m.get('id')} name={m.get('name')} state={state} "
        f"maxRunMinutes={max_run} targetRun={target_run_min}m "
        f"runStartedAt={run_started_str} pausedAt={paused_at_str} cooldownUntil={cooldown_str}"
    )

    if ACTION == "status":
        return 0

    if ACTION == "suspend":
        if state == "running":
            op = api("POST", f"/v1/machines/{urllib.parse.quote(MACHINE_ID)}/suspend", {}, idempotent=True)
            wait_operation(op)
            set_cycle_metadata(m, paused_at=fmt_iso(now))
            print("Suspended machine manually.")
        else:
            print(f"Machine already in state={state}.")
        return 0

    if ACTION == "resume":
        if state in ("suspended", "paused"):
            op = api("POST", f"/v1/machines/{urllib.parse.quote(MACHINE_ID)}/resume", {}, idempotent=True)
            wait_operation(op)
            set_cycle_metadata(m, started_at=fmt_iso(now), paused_at="")
            print("Resumed machine manually.")
        elif state == "stopped":
            op = api("POST", f"/v1/machines/{urllib.parse.quote(MACHINE_ID)}/start", {}, idempotent=True)
            wait_operation(op)
            set_cycle_metadata(m, started_at=fmt_iso(now), paused_at="")
            print("Started machine manually.")
        else:
            print(f"Machine already in state={state}.")
        return 0

    if state == "running":
        if run_started is None:
            run_started = parse_iso(m.get("updatedAt", "")) or now
            set_cycle_metadata(m, started_at=fmt_iso(run_started), paused_at="")
        elapsed_min = (now - run_started).total_seconds() / 60.0
        print(f"Running for {elapsed_min:.1f}m / {target_run_min}m")
        if elapsed_min >= target_run_min:
            print("Reached run target; suspending for pause window...")
            op = api("POST", f"/v1/machines/{urllib.parse.quote(MACHINE_ID)}/suspend", {}, idempotent=True)
            wait_operation(op)
            set_cycle_metadata(m, paused_at=fmt_iso(now))
            print(f"Suspended at {fmt_iso(now)}.")
        return 0

    if state in ("suspended", "paused"):
        if cooldown_until is not None and now < cooldown_until:
            rem_min = (cooldown_until - now).total_seconds() / 60.0
            print(f"In platform cooldown for {rem_min:.1f}m more (until {fmt_iso(cooldown_until)}).")
            return 0

        if paused_at is not None:
            paused_min = (now - paused_at).total_seconds() / 60.0
            print(f"Paused for {paused_min:.1f}m / {PAUSE_MINUTES}m")
            if paused_min >= PAUSE_MINUTES:
                print("Pause window complete; resuming machine...")
                op = api("POST", f"/v1/machines/{urllib.parse.quote(MACHINE_ID)}/resume", {}, idempotent=True)
                wait_operation(op)
                set_cycle_metadata(m, started_at=fmt_iso(now), paused_at="")
                print(f"Resumed at {fmt_iso(now)}.")
            return 0

        print("Machine was paused externally; attempting wake...")
        try:
            api("POST", f"/v1/machines/{urllib.parse.quote(MACHINE_ID)}/wake", {}, timeout=75)
            set_cycle_metadata(m, started_at=fmt_iso(now), paused_at="")
            print(f"Woke machine at {fmt_iso(now)}.")
        except RuntimeError as e:
            print(f"Wake deferred: {e}")
        return 0

    if state == "stopped":
        print("Machine is stopped; starting...")
        op = api("POST", f"/v1/machines/{urllib.parse.quote(MACHINE_ID)}/start", {}, idempotent=True)
        wait_operation(op)
        set_cycle_metadata(m, started_at=fmt_iso(now), paused_at="")
        print(f"Started at {fmt_iso(now)}.")
        return 0

    print(f"Unhandled state={state}; no action taken.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
