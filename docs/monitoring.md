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

## BE subscription

Set a dedicated MONITORING_TOKEN (at least 32 characters) for the single BE
consumer and use Bearer authorization over a private protected transport. Disabled
if unset. GET /v1/monitoring/head returns the committed head and interestRevision.
PUT /v1/monitoring/interest?revision=0&enabled=true uses compare-and-set (409 on
conflict). An active interest persists across WS disconnects. Remove only when
aggregate demand ends. GET /v1/monitoring/replay?generation=1&after=0&head=5
reads up to 500 events at a time. The client keeps head fixed and advances after
only once processing is durable. HTTP 403 indicates missing or invalid credentials.

WS /v1/monitoring/live requires the same header. The first Page is ready with
empty events and the fencing head. Subsequent Page frames follow the committed
sequence. Empty heartbeats convey status. Reconnect from durable state after a
timeout, overflow or 1013. RETENTION, HEAD, GENERATION or HOLE block replay.
Other non-null gaps block current eligibility even when observations can be
stored for audit. UNVERIFIED_BASELINE reflects the unresolved cold-start trace.
The trial trims prefixes older than 24 hours while preserving the anchor. A
transaction timestamp is not evidence of BE knowledge, which BE records locally.
