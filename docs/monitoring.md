# Monitoring v1 · XAU/USD

Local contract, independent of the chart socket. The normative trace is
[monitoring-v1.json](fixtures/monitoring-v1.json). Consumers pin the same bytes.
The terminal advertises monitoring version 1, REAL mode and BID on the authenticated
hello, including the required `probe: true` capability. Only VantageMarkets-Live 13 and XAUUSD are supported here. Generation is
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

## Cold start and historical changes

PROBE uses the TICKS request layout but requires no ACK and cannot advance the
durable cursor. When interest exists with no anchor, MDG enters WARM_UP, samples
a start group and waits for a later native millisecond. It reads the entire
inclusive window, then reads the same fixed bounds again five seconds later.
The start delay (one second) and reread delay are trial settings. A mismatch
keeps the same interval and compares consecutive reads until they agree.
Only then can the baseline transaction commit. Compare every tuple in broker
order including Ask, flags, ordinal and repeated identical ticks. Guard the
commit by interest revision and generation. No PROBE triggers a chart update.

During acquisition MDG also rechecks committed windows with overlap. An audit
mismatch latches HISTORY_CHANGED for this generation. It stops quote progress,
preserves history and keeps independent candle processing available. An old
connection, retry, interest update or reconnect cannot clear that state.
The audit cursor is internal progress, not a broker completeness guarantee.

The Live 13 trial found later additions even after two matching reads.
Only the last millisecond group of the matching window is committed.
All its ordinals have baseline=true on live and replay. Initialize from the last
ordinal. Do not count transitions inside or into the baseline group. Earlier
observations are discarded. A generation from before the baseline marker stays
unverified and must not be joined to a new baseline. A null gap is not proof of
complete broker history. Late additions were also seen after reconnect.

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
stored for audit. HISTORY_CHANGED blocks quote advancement at both peers.
The trial trims prefixes older than 24 hours while preserving the anchor. A
transaction timestamp is not evidence of BE knowledge, which BE records locally.

## Native bars

For XAU/USD interest, the verified terminal supplies 1m, 5m, 15m and 1h
through CopyRates. The shared trial loads up to 128 periods on start and
checks the last eight periods about every 15 seconds. This window cannot
establish arbitrary correction history or complete session coverage.
Page.candleHeads maps each timeframe to its committed change sequence.
Read GET /v1/monitoring/candles?generation=1&frame=15m&after=0&head=7 with
the same Bearer credentials. Each page contains up to 500 immutable revisions.
HTTP 409 means the requested history cannot be established. Use generation,
frame and openTime to identify a native bar. Compare endExclusive to the
market cutoff and local knowledge time to the knowledge cutoff. FetchedAt is
the completion time of the provider read. availableAt records insertion in
the transaction. Only committed rows appear in the REST result and WS head.
MT5_NATIVE retains native OHLCV without claiming universal Bid parity.

To run the BE fixture against an isolated migrated empty database, point
TEST_DATABASE_URL and DATABASE_URL to that database, set a temporary
MONITORING_TOKEN, disable calendar polling, and run
`uv run python -m scripts.seed_monitoring_fixture` followed by
`uv run uvicorn app.main:app`. The fixed fixture has five historical ticks
and seven M15 revisions. It must be stale during the replay integration test.
