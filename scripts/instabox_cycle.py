#!/usr/bin/env python3
"""Check Instabox sandbox status or wake/resume cleanly after cooldownUntil."""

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
ACTION = os.environ.get("CYCLE_ACTION", "status").strip().lower()
TRANSITION_STATES = {"creating", "starting", "stopping", "suspending", "resuming"}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


OPENER = urllib.request.build_opener(NoRedirect)


def parse_iso(val):
    if not val:
        return None
    try:
        return datetime.fromisoformat(val.replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None


def api(method, path, body=None, idempotent=False, timeout=30):
    headers = {"Accept": "application/json", "User-Agent": "instabox-ctl/1.0", "X-API-Key": API_KEY}
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if idempotent:
        headers["Idempotency-Key"] = "ik_" + base64.b32encode(os.urandom(20)).decode().rstrip("=").lower()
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
            raise RuntimeError(f"Operation {op.get('id')} timed out")
        poll = max(1, min(25, left))
        op = api("GET", f"/v1/operations/{urllib.parse.quote(op['id'])}?wait={poll}s", timeout=poll + 15)
    if op.get("state") == "failed":
        raise RuntimeError(f"Operation {op.get('id')} failed: {op.get('error')}")
    return op


def get_machine():
    return api("GET", f"/v1/machines/{urllib.parse.quote(MACHINE_ID)}")


def main():
    if not API_KEY or not MACHINE_ID:
        print("ERROR: INSTABOX_API_KEY and INSTABOX_MACHINE_ID are required", file=sys.stderr)
        return 1
    m = get_machine()
    state = (m.get("state") or "").lower()
    if state in TRANSITION_STATES and m.get("operationId"):
        wait_operation({"id": m["operationId"], "state": "running"})
        m = get_machine()
        state = (m.get("state") or "").lower()

    now = datetime.now(timezone.utc)
    cooldown_until = parse_iso(m.get("cooldownUntil", ""))
    print(
        f"[{now.strftime('%Y-%m-%dT%H:%M:%SZ')}] machine={m.get('id')} state={state} "
        f"maxRunMinutes={m.get('maxRunMinutes')} runStartedAt={m.get('runStartedAt') or '-'} "
        f"cooldownUntil={m.get('cooldownUntil') or '-'}"
    )

    if ACTION == "status":
        return 0
    if ACTION == "suspend":
        if state == "running":
            wait_operation(api("POST", f"/v1/machines/{urllib.parse.quote(MACHINE_ID)}/suspend", {}, idempotent=True))
            print("Suspended.")
        return 0
    if cooldown_until and now < cooldown_until:
        rem = (cooldown_until - now).total_seconds() / 60.0
        print(f"Still in cooldown for {rem:.1f}m; waiting until cooldownUntil.")
        return 0
    if ACTION in ("wake", "resume"):
        if state == "stopped":
            wait_operation(api("POST", f"/v1/machines/{urllib.parse.quote(MACHINE_ID)}/start", {}, idempotent=True))
            print("Started.")
        elif state in ("paused", "suspended"):
            endpoint = "resume" if ACTION == "resume" else "wake"
            wait_operation(api("POST", f"/v1/machines/{urllib.parse.quote(MACHINE_ID)}/{endpoint}", {}, idempotent=True))
            print(f"{endpoint.capitalize()}d.")
        return 0
    print(f"Unknown action={ACTION}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
