"""Runs inside linux-app-tester: the real app is started after a made-up freeze, several times. The message must come each time."""
import json, os, pathlib, subprocess, sys, time
sys.path.insert(0, "/app")
good, rounds = 0, 6
for n in range(rounds):
    d = pathlib.Path(f"/tmp/r{n}/loadguard"); d.mkdir(parents=True)
    (d / "flight.jsonl").write_text(json.dumps({"t": time.time() - 100, "boot": "earlier", "avail": 2e8, "total": 16e9, "swap": 0, "level": 2, "top": [["train.py", 9e9]]}) + "\n")
    p = subprocess.Popen(["python3", "-m", "loadguard", "--background"], env={**os.environ, "PYTHONPATH": "/app", "XDG_STATE_HOME": f"/tmp/r{n}", "XDG_CONFIG_HOME": f"/tmp/r{n}"})
    time.sleep(3); p.terminate(); p.wait(10)
    events = (d / "events.jsonl").read_text() if (d / "events.jsonl").exists() else ""
    good += "train.py 8.4 GB" in events
print("ok  " if good == rounds else "FAIL", f"the message came {good} of {rounds} times"); sys.exit(good != rounds)
