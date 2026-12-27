# Same-chat breaker candidate, offline only

Baseline: `14673ced8e1f20d3b97f9449bd80db09b11e416e`.
Provider contract checked against the project's pinned GOWA v10.9.0 source,
`cc9fb54a997902514c3cbfd9b6b0332e3a919100`.

Python 3.13.18: 121 tests passed (107 baseline tests and 14 new tests).
All input identifiers are synthetic. The provider is faked. The webhook test
uses localhost and synthetic signed event bodies. No provider, user or relay
traffic was sent. No live server, GitHub or live settings changed.

The feature and thresholds are not set in this candidate. It uses a single
explicitly configured existing chat endpoint in `per_minute` mode. The notice
uses existing quota; it cannot send with a full quota, manual STOP, cooldown,
uncertain link or outstanding sends. No fallback chat or retry is configured.
A notice accepted by GOWA is not proof of receipt on the handset. A valid
thumbs-up only records acknowledgement. An authorised operator must separately
verify and approve clearing the trip, and then explicitly start forwarding.

Concurrent tests show that in-flight work occupies capacity without tripping
the relay before the counted threshold. Events beyond that temporary capacity
are dropped, never queued. The breaker is still a volume rule and may stop
legitimate high-volume traffic. Thresholds need review, not a default.

Before live enablement: confirm one exact operator chat/account/device with
owner evidence and current signed event shapes, agree thresholds and whether
silent failure is acceptable (or separately approve an independent fallback),
confirm current signed reaction subscription without changing ordinary reaction
forwarding, and obtain approval for a single supervised real alert and thumbs-up
check. Confirm a quiet change window, state/rollback readiness and safe recovery.
No deployment or configuration should use this candidate as a tested live build.
