# Test model: personas and fleets in testing terms

How the persona work maps to standard testing vocabulary: ISTQB / IEEE 29119 for
the structure, load-testing tools such as k6 or Gatling for the workload words.
Use these terms in issues, reports and reviews.

## The hierarchy

| level          | here                                                                                                      | example                                                                                     |
| -------------- | --------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------- |
| test plan      | which scenarios run, when, and what follows from the verdict                                              | before a release, run the gate on snapshot; on FAIL, don't release (`docs/release-gate.md`) |
| test scenario  | a fleet spec: which test cases, how many executions of each, how they arrive, where, against which client | `release-gate`: basic 30m × 20 on 2 sites, after downloader 45m × 1                         |
| test case      | a persona with a duration and its pass criteria                                                           | browser 20m                                                                                 |
| test execution | one client (VM) running one test case                                                                     | `gvpn-e2e-rm5bv/vm-0`                                                                       |
| test step      | one action with its check                                                                                 | `browse wikipedia`, `ubuntu_image`                                                          |

The strategy above them: end to end on the real network with synthetic users,
judged by what a user sees; the localcluster regression suite
(`docs/regression-catalogue.md`) covers the mechanisms.

## Test case

A test case is defined once: what one user does, for how long, and when that
counts as a failure. Name it by persona and duration: "browser 20m", "downloader
45m".

| part             | where it lives                                                                                                                                                                                                      |
| ---------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| procedure        | the persona in `personas/personas.toml`: weighted actions, think time, sessions, or a fixed sequence                                                                                                                |
| duration         | the group's `duration`, or the spec's as a default for every group                                                                                                                                                  |
| pass criteria    | the persona's `fail` thresholds: `action_fail_rate`, `session_drops`, `rx_stalls`                                                                                                                                   |
| oracle           | each action's check (HTTP 200, sha256 against `SHA256SUMS`, the four required sites of the tour) and the detector (`session_drop`, `rx_stall`); an action still running when the time runs out is `cut`, not judged |
| setup / teardown | preflight, connect, settle / disconnect                                                                                                                                                                             |

The same test case can run in several scenarios: "downloader 45m" alone and
inside the gate. Same case, different load: a difference in the result is a
finding.

| test case          | what it checks                                                                                                                    |
| ------------------ | --------------------------------------------------------------------------------------------------------------------------------- |
| basic, basic-quick | the release tour works through the tunnel: sites, crawl, speed test, ping, 100 MB pulls                                           |
| browser            | page loads stay usable over a long browsing session                                                                               |
| downloader         | one big pull (1.37 GB, sha256 checked) pays PIX deposits mid-transfer; judged on progress, so still downloading at the end passes |
| torrent            | BitTorrent through the tunnel                                                                                                     |
| streamer           | a fixed-bitrate stream plays without underruns                                                                                    |
| uploader           | sustained upstream transfers                                                                                                      |
| chatty             | many small requests, DNS lookups and a WebSocket stay up                                                                          |
| idler              | an idle tunnel doesn't die silently (SURBs, liveness)                                                                             |
| human              | a mixed day of all of the above                                                                                                   |
| chaos              | the tunnel recovers after exit switches, reconnects, worker restarts and packet loss                                              |

## Test execution

One client running one test case, on its own VM, with its own identity, site and
exit. It ends with a verdict, as in TTCN-3:

| verdict      | meaning                                                                                            |
| ------------ | -------------------------------------------------------------------------------------------------- |
| PASS         | the pass criteria held                                                                             |
| FAIL         | a pass criterion broke: too many failed actions, a session drop, an rx stall                       |
| INCONCLUSIVE | blocked: an `infra` event (the environment failed, e.g. the node isn't registered), or nothing ran |
| MISSING      | not executed or aborted: the VM returned no results. Never a pass                                  |

Its log and report: `events.jsonl`, `results.csv`, `report.md` in
`<results>/<workflow>/vm-<i>/`.

## Test scenario

A fleet spec in `personas/fleets/`. It decides everything around the test cases:

| in the spec                                                      | belongs to                                          |
| ---------------------------------------------------------------- | --------------------------------------------------- |
| `persona`, `duration`                                            | the test case                                       |
| `count`                                                          | the scenario: how many executions of that test case |
| `stagger`                                                        | the scenario: arrival (ramp-up)                     |
| `geo_dispersion`                                                 | the scenario: where the executions run              |
| `client_version`, `client_bin`, `network`, `testenv_ref`, `seed` | the scenario: what is tested, on which network      |
| "every execution must pass"                                      | the scenario's pass criteria                        |

Scenario verdict: FAIL if any execution failed, PASS only if every execution
passed, INCONCLUSIVE otherwise. Report: `fleet-report.md`, `fleet-verdict.json`.
Run one: `just fleet personas/fleets/<spec>.toml`; the gate:
`just release-gate`.

| type                      | scenarios                                                         |
| ------------------------- | ----------------------------------------------------------------- |
| smoke                     | `one-each`, `one-each-46`                                         |
| acceptance (quality gate) | `release-gate`                                                    |
| load                      | `browsers-5`, `browsers-30`, `browsers-36-geo`, `browsers-50-geo` |
| stress / spike            | `browsers-30-burst`, `browsers-50-burst`                          |
| capacity (stepped ramp)   | `downloaders-10-ramp`                                             |
| performance (boot time)   | `browsers-10-stagger45`                                           |
| soak / endurance          | none yet: the idler and human test cases need a scenario of hours |

## Test plan

Which scenarios run, when, and what the verdict means for a decision. Today
there is one: the release gate (`docs/release-gate.md`): run `release-gate` on
the snapshot before a release; PASS lets the release go, FAIL stops it,
INCONCLUSIVE means run again. A nightly schedule (gitops CronWorkflow) would be
a second plan around the same scenario.

## Workload terms

| here               | load-testing term                           |
| ------------------ | ------------------------------------------- |
| `count`            | virtual users                               |
| `stagger`          | ramp-up (arrival rate)                      |
| session            | iteration                                   |
| action             | transaction                                 |
| `think`            | think time                                  |
| weighted `actions` | transaction mix (statistical usage testing) |

## Environment and harness

| here                                                           | term                  |
| -------------------------------------------------------------- | --------------------- |
| gitops gvpn-e2e workflow, Proxmox and GCE VMs, `piz-palu-prod` | test environment      |
| identity pool, exits                                           | test data             |
| `personas/runtime.py`                                          | test runner           |
| `personas/gvpn_e2e.py`                                         | test orchestrator     |
| `e2e/harness.mjs`                                              | test driver (browser) |

## Gaps

- No result per test case within a scenario: `fleet-report.md` lists executions
  and the scenario verdict, not "basic 30m: 19 of 20 passed".
- Pass criteria belong to the persona: a stricter test case needs its own
  persona, a scenario can't tighten them.
- Funding isn't a precondition: a Safe too low for a PIX pool refill fails
  connects, and the run reads as FAIL instead of INCONCLUSIVE.
- No traceability: the test cases name what they check (table above), not the
  requirement or risk they cover.
