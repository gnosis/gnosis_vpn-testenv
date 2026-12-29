#!/usr/bin/env bats

# verbs the gvpn-e2e-runner Role grants on a resource of hoprnet.org
verbs() {
    helm template t "$BATS_TEST_DIRNAME/../../charts/gvpn-e2e" -s templates/role.yaml |
        yq ".rules[] | select(.resources[] == \"$1\") | .verbs | join(\" \")"
}

@test "a runner creates and deletes runs" {
    [[ "$(verbs gnosisvpntestruns)" == *create*delete* ]]
}

@test "a runner manages its own scenarios and test cases" {
    for r in gnosisvpntestscenarios gnosisvpntestcases; do
        for v in create update patch delete; do
            [[ "$(verbs "$r")" == *"$v"* ]]
        done
    done
}

@test "a runner only reads environments, SUTs and clients" {
    for r in gnosisvpntestenvironments gnosisvpnsuts gnosisvpnclients; do
        [[ "$(verbs "$r")" == "get list watch" ]]
    done
}
