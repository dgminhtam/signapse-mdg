# Binance Spot monitoring · BTC/USDT

Local producer contract for the isolated P1 trial. The chart ticker, MT5 Bid
and Spot trade streams are independent. No exchange API key or trading scope
is needed. The source uses the existing official Spot SDK with the public
[raw trade stream](https://github.com/binance/binance-spot-api-docs/blob/master/web-socket-streams.md#trade-streams),
[historical trades](https://github.com/binance/binance-spot-api-docs/blob/master/rest-api.md#old-trade-lookup)
and UTC klines.

## Run locally

Use a private deployment with a dedicated disposable PostgreSQL database,
an active BINANCE_SPOT / BTCUSDT mapping for BTC/USDT, MONITORING_TOKEN
of at least 32 characters and BINANCE_MONITORING_ENABLED=true. Run
`uv run python -m alembic upgrade head` then `uv run uvicorn app.main:app`.
Disable unrelated calendar polling for a stand-alone test. Use a single
acquisition worker. The flag is off by default. Network URLs and request
timeouts use the existing Binance settings. Keep bearer credentials out of logs.

## Contract and recovery

Prefix /v1/monitoring/binance. Use the bearer token on both HTTP and WS.
The generated OpenAPI describes the HTTP operations. The prefix has its own
interest, generation, journal, gap log and candle revisions.

- GET /head returns the committed sequence, first retained sequence,
  interestRevision, ownerEpoch, interested, gap and candleHeads. The
  streamId is BINANCE_SPOT/BTCUSDT/LAST.
- PUT /interest takes generation, revision, ownerEpoch and enabled.
  Use the generation and revision just read, plus the durable demand owner's
  epoch. Stale writes return 409. Only the owner reconciles demand. The
  last socket closing leaves collection active until demand is removed.
- WS /live starts with an empty ready page at H. Buffer new pages while
  fetching GET /replay?generation=1&after=0&head=H in pages of at most 500.
  Replace the example numbers with the recorded generation and durable cursor.
  Keep H fixed. A slow consumer must reconcile after a timeout or 1013.
  Replayed events preserve seq, tradeId, ms, eventTime, receivedAt, availableAt,
  last, quantity, buyerMaker, baseline and continuityGap. The native trade time
  is UTC ms, price and size are decimal strings. The first event seeds state.
  Distinct trade IDs can have identical timestamps and prices.
- GET /candles takes generation, frame, after and head from the series
  watermark. UTC intervals 1m, 5m, 15m, 1h use BINANCE_SPOT_LAST, closed
  native OHLCV and exclusive end. The initial sample requests 128 periods,
  then rechecks eight periods about every 15 seconds. Missing history is
  unavailable. No claim of arbitrary correction coverage.

On first subscribe the gateway compares the first WS trade to its REST row.
After reconnect it reads an inclusive anchor through a fixed WS target,
overlapping REST pages and checking every ID and payload before advancing.
Up to 8,192 incoming trades can wait. The live writer flushes at 25 trades
or 10 ms after dequeuing the first. A transaction commits rows with the cursor.
Unverified edges never enter the committed sequence. The gap log retains outage
evidence after complete recovery. A non-null page gap blocks current eligibility.
Conflicting payload latches HISTORY_CHANGED. Missing IDs, queue overflow, stale
or unavailable sources require recovery from the durable anchor. Retention
trims prefixes older than 24 hours in bounded batches, keeping the anchor.
HTTP 403 rejects missing or invalid credentials. Replay outside retention
signals RETENTION. Do not infer a trade path from candles.

## Verify

Run `uv run python -m scripts.verify_binance_monitor --head H` against the
same trial database. This is a read-only comparison with public REST history.
Use --after to limit the range. Ensure retained history covers the fixed head.
Run integration tests against a separate, empty TEST_DATABASE_URL. They reset
the schema. For the BE test use a separate disposable BE database.
