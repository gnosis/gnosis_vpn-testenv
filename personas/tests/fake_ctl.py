#!/usr/bin/env python3
"""A gnosis_vpn-ctl stand-in: a running worker with the exits in $FAKE_CTL_EXITS (comma list, all routable and
graded); connect to an id in $FAKE_CTL_DEAD never completes, a quick probe of one in $FAKE_CTL_QP_FAIL fails.
State lives in $FAKE_CTL_STATE."""
import json
import os
import sys
import time

state_file = os.environ["FAKE_CTL_STATE"]
state = json.load(open(state_file)) if os.path.exists(state_file) else {"connected": None, "mode": "running"}
state.setdefault("qp", {})
args = [a for a in sys.argv[1:] if a not in ("-o", "json")]
exits = os.environ.get("FAKE_CTL_EXITS", "a,b").split(",")
dead = os.environ.get("FAKE_CTL_DEAD", "").split(",")
qp_fail = os.environ.get("FAKE_CTL_QP_FAIL", "").split(",")

if args == ["--version"]:
    print("gnosis_vpn-ctl 0.0.0-fake")
elif args == ["status"]:
    conn = {"type": "connected", "destination": state["connected"]} if state["connected"] else {"type": "disconnected"}
    dests = [{"destination": {"id": e}, "route_health": {"state": {"type": "routable"}, "percent_of_best": 100,
                                                         "quick_probe": state["qp"].get(e)}} for e in exits]
    print(json.dumps({"type": "status", "data": {"run_mode": {"type": state.get("mode", "running")}, "connection": conn,
                                                 "destinations": dests}}))
elif args[:1] == ["connect"]:
    state["connected"] = None if args[1] in dead else args[1]
elif args[:1] == ["quickprobe"]:
    now = time.time() * 1000
    state["qp"][args[1]] = ({"type": "failed", "checked_at": now, "error": "timeout"} if args[1] in qp_fail else
                            {"type": "checked", "checked_at": now, "status_rtt": 80, "load": {"slots": {"available": 3}}})
elif args == ["disconnect"]:
    state["connected"] = None
elif args == ["stop-client"]:
    state.update(connected=None, mode="not_running")
elif args[:1] == ["start-client"]:
    state["mode"] = "running"
elif args == ["nerd-stats"]:
    state["packets"] = state.get("packets", 0) + int(os.environ.get("FAKE_CTL_PACKETS", "0"))
    print(json.dumps({"type": "nerd_stats", "data": {"type": "connected",
                                                     "conn": {"main_surb": {"consumed": state["packets"]}}}}))
else:
    sys.exit(1)
json.dump(state, open(state_file, "w"))
