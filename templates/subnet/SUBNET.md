# SUBNET — {{NAME}} (netuid {{NETUID}}, {{NETWORK}})

<!-- Stable brief written at onboarding (analyzer) and corrected when upstream changes it. Facts with sources:
     every claim about scoring cites a file:line in upstream/ or a URL. Unknowns are written as UNKNOWN. -->

## Summary
One paragraph: what the subnet produces, who pays for it, what a miner actually does.

## Mechanism
What miners submit or serve, how and when validators evaluate it, how results become weights.

## Scoring (exact)
The formula, tie-breaks, thresholds and winner-take-all / top-k rules — with `upstream/<repo>/path:line` citations.

## Eligibility and rules
Registration requirements, commitment format, deadlines, anti-copy / duplicate-submission rules, blacklist triggers.
Breaking a rule can forfeit every hotkey at once: list each rule and how we stay inside it.

## Economics
Emission split, burn (registration) cost behaviour, immunity period, max UIDs, pruning rule.

## Evaluation parity
How to reproduce validator scoring locally, which parts cannot be reproduced (hidden tasks, private data),
and the measured gap between local and on-chain scores.

## Limit analysis
The ceiling for the deciding metric and the argument for it: a theoretical bound, a scoring cap, or saturation
evidence (independent approaches plateauing at the same value). Until this exists, the crown status is not `at-limit`.

## Cadence
How often evaluation happens, when submissions take effect, typical upstream release rhythm.

## Sources
- upstream repos: see subnet.toml
