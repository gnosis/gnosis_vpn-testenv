#!/usr/bin/env bats
# Offline tests for scripts/gvpn-e2e/logs.sh, testrun.sh and debug.sh against a fake kubectl.

setup() {
    export PATH="${BATS_TEST_DIRNAME}/fakes:${PATH}"
    export FAKE_KUBECTL_LOG="${BATS_TEST_TMPDIR}/kubectl.log"
    export GVPN_E2E_POLL=0 GVPN_E2E_RETRY=0 GVPN_E2E_DRAIN=2
    logs="${BATS_TEST_DIRNAME}/../gvpn-e2e/logs.sh"
    testrun="${BATS_TEST_DIRNAME}/../gvpn-e2e/testrun.sh"
    debug="${BATS_TEST_DIRNAME}/../gvpn-e2e/debug.sh"
    out="${BATS_TEST_TMPDIR}/out"
    printf 'kind: GnosisVPNTestRun\n' >"${BATS_TEST_TMPDIR}/run.yaml"
}

@test "logs writes one file per pod and the console log is the one of the guest" {
    run "$logs" e2e-fake-abc "$out"
    [ "$status" -eq 0 ]
    [ -f "$out/virt-launcher-e2e-fake-abc-0-x1.log" ]
    [ -f "$out/virt-launcher-e2e-fake-abc-1-x1.log" ]
    grep -q "guest-console-log" "$out/virt-launcher-e2e-fake-abc-0-x1.log"
    grep -q "compute" "$out/virt-launcher-e2e-fake-abc-0-x1.launcher.log"
}

@test "logs writes the run, its clients and only its events" {
    run "$logs" e2e-fake-abc "$out"
    [ -s "$out/run.yaml" ]
    grep -q "e2e-fake-abc-0" "$out/clients.json"
    ! grep -q "other-0" "$out/clients.json"
    grep -q "e2e-fake-abc-0" "$out/events.txt"
    ! grep -q "Started other" "$out/events.txt"
}

@test "logs fails and says which pod is missing, after writing the others" {
    FAKE_NO_POD=e2e-fake-abc-1 run "$logs" e2e-fake-abc "$out"
    [ "$status" -eq 1 ]
    [[ "$output" == *"e2e-fake-abc-1"* ]]
    [ -f "$out/virt-launcher-e2e-fake-abc-0-x1.log" ]
}

@test "logs without a run is a usage error" {
    run "$logs"
    [ "$status" -eq 2 ]
}

@test "testrun creates the run, waits for its end and collects the logs" {
    FAKE_RUN_PHASES="Pending Running Succeeded" run "$testrun" "${BATS_TEST_TMPDIR}/run.yaml" "$out"
    [ "$status" -eq 0 ]
    grep -q "^-n gvpn-e2e create -f ${BATS_TEST_TMPDIR}/run.yaml" "$FAKE_KUBECTL_LOG"
    [ -f "$out/virt-launcher-e2e-fake-abc-0-x1.log" ]
}

@test "testrun exits 1 when the run failed, and still collects the logs" {
    FAKE_RUN_PHASES="Running Failed" run "$testrun" "${BATS_TEST_TMPDIR}/run.yaml" "$out"
    [ "$status" -eq 1 ]
    [ -f "$out/virt-launcher-e2e-fake-abc-0-x1.log" ]
}

@test "testrun with a file that does not exist is a usage error" {
    run "$testrun" "${BATS_TEST_TMPDIR}/nope.yaml"
    [ "$status" -eq 2 ]
}

@test "every kubectl call of testrun and its logs carries the context and the namespace" {
    GVPN_E2E_CONTEXT=staging GVPN_E2E_NAMESPACE=other run "$testrun" "${BATS_TEST_TMPDIR}/run.yaml" "$out"
    [ "$status" -eq 0 ]
    ! grep -v "^--context staging -n other " "$FAKE_KUBECTL_LOG"
}

@test "debug of a machine that is not running suggests logs on the same context and namespace" {
    # the fake's pod line has no phase, so the machine counts as not running
    GVPN_E2E_CONTEXT=staging run "$debug" smoke 1
    [ "$status" -eq 1 ]
    [[ "$output" == *"e2e-fake-abc-1"*"is not running"* ]]
    ! grep -v "^--context staging -n gvpn-e2e " "$FAKE_KUBECTL_LOG"
}

@test "debug with an execution that is not a number is a usage error" {
    run "$debug" smoke first
    [ "$status" -eq 2 ]
}

@test "testrun streams the console of every pod while it waits, with timestamps, and takes no snapshot of it" {
    FAKE_RUN_PHASES="Running Succeeded" run "$testrun" "${BATS_TEST_TMPDIR}/run.yaml" "$out"
    [ "$status" -eq 0 ]
    grep -q "logs -f --timestamps virt-launcher-e2e-fake-abc-0-x1 -c guest-console-log" "$FAKE_KUBECTL_LOG"
    grep -q "^2026-01-01T00:00:02.000000000Z line 2$" "$out/virt-launcher-e2e-fake-abc-1-x1.log"
    ! grep -q "logs --timestamps virt-launcher-e2e-fake-abc-0-x1 -c guest-console-log" "$FAKE_KUBECTL_LOG"
    [ ! -e "$out/.following" ]
}

@test "a stream that is cut while the pod runs resumes from its last timestamp, and the lines it repeats are dropped" {
    FAKE_POD_PHASES="Running Succeeded" run "$testrun" "${BATS_TEST_TMPDIR}/run.yaml" "$out"
    [ "$status" -eq 0 ]
    [ "$(grep -c "line" "$out/virt-launcher-e2e-fake-abc-0-x1.log")" -eq 2 ]
    grep -q "logs -f --timestamps --since-time 2026-01-01T00:00:02.000000000Z virt-launcher-e2e-fake-abc-0-x1" "$FAKE_KUBECTL_LOG"
}

@test "a pod whose stream gave nothing gets a snapshot at the end, and the streamed one does not" {
    FAKE_FOLLOW_FAIL=e2e-fake-abc-1 run "$testrun" "${BATS_TEST_TMPDIR}/run.yaml" "$out"
    [ "$status" -eq 0 ]
    grep -q "guest-console-log" "$out/virt-launcher-e2e-fake-abc-1-x1.log"
    ! grep -q "guest-console-log" "$out/virt-launcher-e2e-fake-abc-0-x1.log"
    grep -q "line 1" "$out/virt-launcher-e2e-fake-abc-0-x1.log"
}

@test "a machine that stays up does not hold the end: the streams are stopped after the drain and no kubectl is left" {
    FAKE_POD_PHASES=Running FAKE_FOLLOW_HANG=1 run timeout 20 "$testrun" "${BATS_TEST_TMPDIR}/run.yaml" "$out"
    [ "$status" -eq 0 ]
    grep -q "line 2" "$out/virt-launcher-e2e-fake-abc-0-x1.log"
    ! pgrep -f "fakes/kubectl -n gvpn-e2e logs -f"
}

@test "debug opens the latest run of the scenario, not the oldest" {
    FAKE_OLD_RUN=1 run "$debug" smoke 1
    [ "$status" -eq 1 ]
    [[ "$output" == *"e2e-fake-abc-1"* ]]
    [[ "$output" != *"e2e-fake-old"* ]]
}
