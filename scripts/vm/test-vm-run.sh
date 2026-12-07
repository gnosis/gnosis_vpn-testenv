#!/usr/bin/env bash
# Tests vm-run.sh without a Proxmox host: a fake `ssh` on the PATH plays the host. It answers `qm agent ... ping` and
# runs `qm guest exec ... -- CMD ARGS` locally, printing the JSON that the real guest agent returns. This checks the
# argument quoting, the result files, the exit codes, the output directory rules and the collect path handling.
# The libvirt transport gets a fake `virsh` and `sudo` instead, so its guest-exec program runs for real.
# The real agent, the real timeout kill inside a VM and the Proxmox API are not covered here.
set -uo pipefail
cd "$(dirname "$0")" || exit 1
RUN="$PWD/vm-run.sh"
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
mkdir -p "$WORK/bin"

cat >"$WORK/bin/ssh" <<'EOF'
#!/usr/bin/env python3
import json, os, shlex, shutil, subprocess, sys
if not sys.argv[-1].startswith('qm '):  # libvirt transport: bash runs it, with the fake sudo and virsh below
    os.execvp('bash', ['bash', '-c', sys.argv[-1]])
cmd = shlex.split(sys.argv[-1])  # the host shell parses the command string, as on the real host
if cmd[:2] == ['qm', 'agent']:
    sys.exit(0)
assert cmd[:3] == ['qm', 'guest', 'exec'], cmd
rest = cmd[cmd.index('--') + 1:]
stdin = sys.stdin.buffer.read()
if rest[-1] == 'FAKE_TRANSPORT_ERROR' or b'FAKE_TRANSPORT_ERROR' in stdin:
    sys.exit(255)
rest = [shutil.which('bash') if a == '/bin/bash' else a for a in rest]  # hosts without /bin/bash (NixOS)
p = subprocess.run(rest, input=stdin, capture_output=True)
print(json.dumps({'exited': 1, 'exitcode': p.returncode, 'out-data': p.stdout.decode(), 'err-data': p.stderr.decode()}))
EOF
# shellcheck disable=SC2016 # the fake's own "$1" and "$@"
printf '#!/bin/sh\n[ "$1" = -n ] && shift\nexec "$@"\n' >"$WORK/bin/sudo"
# virsh qemu-agent-command: guest-exec runs the command at once and keeps its status for guest-exec-status
cat >"$WORK/bin/virsh" <<'EOF'
#!/usr/bin/env python3
import base64, json, os, shutil, subprocess, sys
dom, req = sys.argv[-2], json.loads(sys.argv[-1])
assert dom == 'gvpn-e2e', dom
state = os.environ['FAKE_AGENT_DIR']
if req['execute'] == 'guest-ping':
    print(json.dumps({'return': {}}))
elif req['execute'] == 'guest-exec':
    a = req['arguments']
    stdin = base64.b64decode(a.get('input-data', ''))
    if b'FAKE_TRANSPORT_ERROR' in stdin:
        sys.exit(1)
    argv = [shutil.which('bash') if x == '/bin/bash' else x for x in [a['path']] + a['arg']]
    p = subprocess.run(argv, input=stdin, capture_output=True)
    pid = len(os.listdir(state)) + 1
    json.dump({'exited': True, 'exitcode': p.returncode, 'out-data': base64.b64encode(p.stdout).decode(),
               'err-data': base64.b64encode(p.stderr).decode()}, open(f'{state}/{pid}', 'w'))
    print(json.dumps({'return': {'pid': pid}}))
else:
    print(json.dumps({'return': json.load(open(f"{state}/{req['arguments']['pid']}"))}))
EOF
chmod +x "$WORK/bin/ssh" "$WORK/bin/sudo" "$WORK/bin/virsh"
export PATH="$WORK/bin:$PATH" FAKE_AGENT_DIR="$WORK/agent"
mkdir -p "$FAKE_AGENT_DIR"

fail() {
    echo "FAIL: $1" >&2
    exit 1
}
run() { "$RUN" --host fake --vmid 100 "$@" >"$WORK/stdout" 2>"$WORK/stderr"; }

printf '#!/bin/bash\necho hello\necho oops >&2\nexit 7\n' >"$WORK/fail7.sh"
printf '#!/bin/bash\necho second\n' >"$WORK/ok.sh"
printf '#!/bin/bash\nsleep 30\n' >"$WORK/slow.sh"
printf '#!/bin/bash\n# FAKE_TRANSPORT_ERROR\n' >"$WORK/transport.sh"

# a failing step: output, stderr, exit code and the result directory name come back; the run stops there
run --script "$WORK/fail7.sh" --script "$WORK/ok.sh" --out "$WORK/r1"
[ $? -eq 1 ] || fail "failing step should exit 1"
[ "$(cat "$WORK"/r1/step-1-fail7.sh/stdout)" = "hello" ] || fail "stdout"
[ "$(cat "$WORK"/r1/step-1-fail7.sh/stderr)" = "oops" ] || fail "stderr"
[ "$(cat "$WORK"/r1/step-1-fail7.sh/exitcode)" = "7" ] || fail "exitcode"
[ ! -d "$WORK"/r1/step-2-ok.sh ] || fail "a failed step must stop the run"
echo "ok: output, exit code and step directory; a failed step stops the run"

# --keep-going runs the next step
run --script "$WORK/fail7.sh" --script "$WORK/ok.sh" --keep-going --out "$WORK/r2"
[ "$(cat "$WORK"/r2/step-2-ok.sh/stdout)" = "second" ] || fail "--keep-going"
echo "ok: --keep-going runs the later steps"

# all steps passing exit 0
run --script "$WORK/ok.sh" --out "$WORK/r3" || fail "passing run should exit 0"
echo "ok: a passing run exits 0"

# the readiness command: arguments with spaces and quotes survive, a failing one exits 3
mkdir -p "$WORK/dir with space"
touch "$WORK/dir with space/ready"
run --script "$WORK/ok.sh" --ready-cmd "test -f '$WORK/dir with space/ready'" --ready-timeout 10 --out "$WORK/r4" || fail "ready command with spaces"
echo "ok: a readiness command with spaces and quotes runs as written"
run --script "$WORK/ok.sh" --ready-cmd "test -f '$WORK/no such file'" --ready-timeout 1 --out "$WORK/r5"
[ $? -eq 3 ] || fail "never ready should exit 3"
[ -s "$WORK/r5/ready.log" ] || fail "ready.log"
echo "ok: a readiness command that never succeeds exits 3 with ready.log"

# collect with a space in the path, then the failure modes
mkdir -p "$WORK/vm out"
echo data >"$WORK/vm out/a.txt"
run --script "$WORK/ok.sh" --collect "$WORK/vm out" --out "$WORK/r6" || fail "collect"
[ "$(cat "$WORK/r6/files/a.txt")" = "data" ] || fail "collected file"
echo "ok: a collected directory with a space comes back"
run --script "$WORK/ok.sh" --collect "$WORK/nope" --out "$WORK/r7"
[ $? -eq 4 ] || fail "missing collect dir should exit 4"
[ -s "$WORK/r7/collect.err" ] && [ ! -d "$WORK/r7/files" ] || fail "collect.err and no partial files"
echo "ok: a missing collect directory exits 4 without partial files"

# a step over its limit is killed (inside the VM, here by the local stand-in) and recorded as a timeout
run --script "$WORK/slow.sh" --timeout 2 --out "$WORK/r10"
[ $? -eq 1 ] || fail "a timed out step should exit 1"
[ "$(cat "$WORK"/r10/step-1-slow.sh/exitcode)" = "timeout" ] || fail "timeout is recorded"
echo "ok: a step over its limit is recorded as a timeout"

# a transport error is not a timeout
run --script "$WORK/transport.sh" --out "$WORK/r8"
[ $? -eq 5 ] || fail "transport error should exit 5"
[ "$(cat "$WORK"/r8/step-1-transport.sh/exitcode)" = "transport-error" ] || fail "transport-error is not recorded as a timeout"
echo "ok: a transport error exits 5 and is not recorded as a timeout"

# the output directory rules
mkdir -p "$WORK/used"
touch "$WORK/used/old"
run --script "$WORK/ok.sh" --out "$WORK/used"
[ $? -eq 2 ] || fail "a non-empty --out should exit 2"
run --vmid x --script "$WORK/ok.sh" --out "$WORK/r9"
[ $? -eq 2 ] || fail "usage error should exit 2"
echo "ok: a non-empty --out and a bad usage exit 2"

# the libvirt transport: same results through virsh guest-exec on a plain KVM host
lrun() { "$RUN" --host fake --transport libvirt --vmid gvpn-e2e "$@" >"$WORK/stdout" 2>"$WORK/stderr"; }
lrun --script "$WORK/fail7.sh" --script "$WORK/ok.sh" --keep-going --ready-cmd "test -f '$WORK/dir with space/ready'" \
    --collect "$WORK/vm out" --out "$WORK/l1"
[ $? -eq 1 ] || fail "libvirt: failing step should exit 1"
[ "$(cat "$WORK"/l1/step-1-fail7.sh/stdout)" = "hello" ] || fail "libvirt: stdout"
[ "$(cat "$WORK"/l1/step-1-fail7.sh/stderr)" = "oops" ] || fail "libvirt: stderr"
[ "$(cat "$WORK"/l1/step-1-fail7.sh/exitcode)" = "7" ] || fail "libvirt: exitcode"
[ "$(cat "$WORK"/l1/step-2-ok.sh/stdout)" = "second" ] || fail "libvirt: second step"
[ "$(cat "$WORK/l1/files/a.txt")" = "data" ] || fail "libvirt: collected file"
echo "ok: libvirt transport runs the steps, the readiness command and the collect"
lrun --script "$WORK/slow.sh" --timeout 2 --out "$WORK/l2"
[ "$(cat "$WORK"/l2/step-1-slow.sh/exitcode)" = "timeout" ] || fail "libvirt: timeout is recorded"
lrun --script "$WORK/ok.sh" --ready-cmd false --ready-timeout 1 --out "$WORK/l5"
[ $? -eq 3 ] || fail "libvirt: never ready should exit 3"
lrun --script "$WORK/transport.sh" --out "$WORK/l3"
[ $? -eq 5 ] || fail "libvirt: transport error should exit 5"
"$RUN" --host fake --transport libvirt --vmid 'bad name' --script "$WORK/ok.sh" --out "$WORK/l4" 2>/dev/null
[ $? -eq 2 ] || fail "libvirt: a bad domain name should exit 2"
echo "ok: libvirt transport records timeouts and transport errors, and checks the domain name"
