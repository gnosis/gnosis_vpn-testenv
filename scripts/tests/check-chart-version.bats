#!/usr/bin/env bats

setup() {
    script="$BATS_TEST_DIRNAME/../check-chart-version.sh"
    repo="$BATS_TEST_TMPDIR/repo"
    mkdir -p "$repo/charts/demo" && cd "$repo"
    git init -q -b main && git config user.email t@t && git config user.name t
    printf 'name: demo\nversion: 0.1.0\n' > charts/demo/Chart.yaml
    echo a > charts/demo/values.yaml
    git add -A && git commit -qm base
    git switch -qc change
}

set_version() { printf 'name: demo\nversion: %s\n' "$1" > charts/demo/Chart.yaml; }

@test "an unchanged chart passes without a bump" {
    run "$script" charts/demo main
    [ "$status" -eq 0 ]
}

@test "a changed chart with the same version fails" {
    echo b > charts/demo/values.yaml
    run "$script" charts/demo main
    [ "$status" -eq 1 ]
    [[ "$output" == *"bump version"* ]]
}

@test "a changed chart with a lower version fails" {
    set_version 0.0.9
    run "$script" charts/demo main
    [ "$status" -eq 1 ]
}

@test "a changed chart with a higher version passes (0.10.0 is higher than 0.9.0)" {
    set_version 0.9.0 && git commit -qam v9 && git switch -q main && git merge -q change && git switch -qc change2
    echo b > charts/demo/values.yaml; set_version 0.10.0
    run "$script" charts/demo main
    [ "$status" -eq 0 ]
}

@test "a version that is already released fails" {
    set_version 0.2.0
    git update-ref refs/tags/helm-demo-0.2.0 main
    run "$script" charts/demo main
    [ "$status" -eq 1 ]
    [[ "$output" == *"already released"* ]]
}

@test "a new chart passes" {
    mkdir charts/new && printf 'name: new\nversion: 0.1.0\n' > charts/new/Chart.yaml
    git add charts/new
    run "$script" charts/new main
    [ "$status" -eq 0 ]
}
