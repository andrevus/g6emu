"""Start the G6 Entry and hub emulators from the app options; stop the app if either exits."""
import json
import os
import subprocess
import sys
import time

opts = json.load(open("/data/options.json"))
ip, controller = opts["ip"], opts["controller"]
env = dict(os.environ, G6EMU_BIND=ip)
for key, var in (("source", "G6EMU_SOURCE"), ("source_sub", "G6EMU_SOURCE_SUB"),
                 ("snapshot_url", "G6EMU_SNAPSHOT_URL"), ("package_source", "G6EMU_PACKAGE_SOURCE"),
                 ("detect", "G6EMU_DETECT"), ("detect_fps", "G6EMU_DETECT_FPS")):
    if opts.get(key):
        env[var] = str(opts[key])
if opts.get("plates"):
    env["G6EMU_PLATES"] = "1"
hub_env = dict(env)
if opts.get("unlock_event"):
    hub_env["G6EMU_HASS_EVENT"] = opts["unlock_event"]
common = ["--controller", controller, "--ip", ip]
procs = [
    subprocess.Popen(["g6emu", "-v", "run", "--state-dir", "/data/state", *common], env=env),
    subprocess.Popen(["g6emu", "-v", "hub", "--state-dir", "/data/state-hub", *common], env=hub_env),
]
while all(p.poll() is None for p in procs):
    time.sleep(2)
for p in procs:
    if p.poll() is None:
        p.terminate()
sys.exit(1)
