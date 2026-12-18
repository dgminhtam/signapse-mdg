# Monitoring v1 · XAU/USD

Local contract, independent of the chart socket. The normative trace is
[monitoring-v1.json](fixtures/monitoring-v1.json). Consumers pin the same bytes.
The terminal advertises monitoring version 1, REAL mode and BID on the authenticated
hello. Only VantageMarkets-Live 13 and XAUUSD are supported here. Generation is
assigned by MDG for the active mapping and returned by the terminal. Never use the
adapter alias as broker identity.

MDG sends tab separated TICKS, request id, generation, inclusive native start ms
(0 means establish a fresh last-ms group), fixed native upper ms (0 selects latest).
The ticks reply contains id, generation, seq (TCP session), complete, until and ticks.
First and last (ms, ordinal) in ticks are the inclusive cursors. Ordinal starts at
zero in each native millisecond. Keep repeated identical rows, flags and Ask changes.
A page may end before until. Re-read its entire boundary on the next request.
ACK, id, committed ms and ordinal follow durable commit. After disconnect the server
uses the durable anchor for the next request, regardless of ACK delivery.

PARTIAL, GENERATION, ANCHOR, CONFLICT and ORDER stop advancement. A new source
needs a fresh generation and baseline. A gap cannot establish a crossing.
A replayed page starting before the anchor must also match retained earlier rows.
Session sequence is unrelated to the committed observation sequence.
