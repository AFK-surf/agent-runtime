"""Stream Pion's per-test events and identify stalled Windows test processes."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time


def monitor(child, events, timeout=90):
    active = {}
    offset = 0
    while True:
        status = child.poll()
        if events.exists():
            with events.open("rb") as stream:
                stream.seek(offset)
                for line in stream:
                    if not line.endswith(b"\n"):
                        break  # Re-read a partial append on the next pass.
                    offset += len(line)
                    event = json.loads(line)
                    kind = event["event"]
                    if kind == "unit_start":
                        name = event["pkg"] + "::" + ", ".join(event["tests"])
                        active[event["unit"]] = (name, time.monotonic())
                        print("START", name, flush=True)
                    elif kind == "unit_done":
                        name, _ = active.pop(event["unit"])
                        result = "PASS" if event["ok"] else "FAIL"
                        print(result, name, event["duration_ms"], "ms", flush=True)
        if status is not None:
            return status
        now = time.monotonic()
        if any(now - start >= timeout for _, start in active.values()):
            for name, start in active.values():
                age = now - start
                level = "error" if age >= timeout else "notice"
                print(f"::{level}::Still running {name} after {age:.1f}s", flush=True)
            return 124
        time.sleep(0.25)


def main():
    with tempfile.TemporaryDirectory() as tmp:
        events = Path(tmp) / "tests.ndjson"
        args = ["pionc", "test", "--locked", "--isolate", "--events", str(events), *sys.argv[1:], "."]
        with subprocess.Popen(args) as child:
            try:
                return monitor(child, events)
            finally:
                if child.poll() is None:
                    if os.name == "nt":
                        subprocess.run(["taskkill", "/PID", str(child.pid), "/T", "/F"], timeout=10)
                    if child.poll() is None:
                        child.kill()


if __name__ == "__main__":
    sys.exit(main())
