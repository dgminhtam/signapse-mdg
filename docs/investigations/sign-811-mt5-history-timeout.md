# SIGN-811 — Điều tra timeout khi tải XAU/USD D1

## Kết luận

Mã hiện hành xác định điểm chờ timeout ở adapter MT5: `MT5Provider.fetch_candles` chờ khóa RPC, gửi `RATES`, rồi chờ phản hồi cuối cùng hoặc lặp lại khi MT5 trả `LOADING`. Một deadline 15 giây bao trùm toàn bộ các bước này. Đọc cache và DB diễn ra trước lời gọi adapter.

Phép replay cô lập phân biệt được dữ liệu thiếu với provider không phản hồi: 45 bar MT5 được trả đúng giờ tạo một kết quả partial có thứ tự và không trùng; nếu page RATES cũ hơn không phản hồi sau page đó, request thất bại với provider error có `retryable=True`. Route `/v1/candles` chuyển lỗi này thành HTTP 503. Vì vậy, riêng việc nhận ít hơn 75 bar không làm adapter timeout; một lời gọi RATES đang chờ (hoặc chờ lấy RPC lock) mới làm request lỗi.

Không đủ bằng chứng để xác định vì sao MT5 đã chờ 15 giây cho request được nêu trong SIGN-807, hoặc request đó timeout ở page RATES thứ mấy. Jira không có trace MDG/MT5 thô, openTime đầy đủ hay revision backend khớp với build giao diện. Kết luận giới hạn ở điểm timeout theo mã và hành vi trong phép mô phỏng, không xác nhận root cause của incident, lỗi đã được sửa, hoặc QA đạt.

## Revision và phạm vi bằng chứng

- Mã được khảo sát: `0806bd048ba8d82a1ca4bcf34ecde951f40a2f16`, nhánh `origin/dev`. Điểm bắt đầu do issue nêu là `f254d8f`; mã hiện tại vẫn chứa đường đi `app/services/candle_count.py` → `app/providers/mt5.py` → `/v1/candles`.
- SIGN-807 ghi nhận Dev UI build `ztXNOrdRLawqYSeR4eq-F` ngày 2026-12-13. Jira không cho biết MDG image/revision đang chạy cùng build này. Build UI không được coi là revision backend.
- Jira nêu một request ID mẫu nhưng không đính kèm access log, log provider, RATES trace hay danh sách timestamp. Báo cáo này không chép UUID, URL dashboard, thông tin thiết bị/người dùng, payload giá hoặc credential.
- Test dùng OHLC tổng hợp, token giả, repository trong RAM và TCP peer trên localhost. Không đọc/ghi DB dùng chung, không gọi MT5 thật, không lưu dữ liệu incident thô.
- Replay dùng canonical symbol `XAU/USD` và mapping `MT5_VANTAGE_DEMO:XAUUSD`. Không truy vấn registry để xác nhận `assetId=5` ở môi trường báo lỗi. Các mốc nến dưới đây là fixture tổng hợp theo lịch broker hiện tại, không phải tập openTime của incident.

## Đường đi trong mã

1. `/v1/candles` đọc query `count`, `to`, symbol và timeframe. `countBack` của chart không phải tham số MDG; việc chuyển thành `count=75` trong request lỗi chưa thể xác nhận vì không có query string gốc. [Route](../../app/api/routes_candles.py#L243)
2. Count service bắt đầu tại mốc backward, đọc snapshot hiện tại từ cache và chọn các open D1 đủ điều kiện. Với mốc lịch sử năm 2007, snapshot forming hiện tại không khớp page. [Count scan](../../app/services/candle_count.py#L112)
3. Service đọc complete rows trong DB cho page, rồi gọi provider khi số open DB/cache ít hơn số slot yêu cầu. Provider bars chỉ được giữ nếu openTime sau chuẩn hóa nằm đúng trong tập slot. Khi gộp, openTime là khóa nên dữ liệu trùng được loại bỏ; DB được ưu tiên. [Page load và merge](../../app/services/candle_count.py#L257)
4. MT5 adapter dùng `PAGE_SIZE=128`. Một phản hồi `OK` có 45 bar là page hợp lệ và adapter trả ngay vì `45 < 128`. Nếu service vẫn chưa đủ 75 nến phân biệt, count scan tiếp tục với page cũ hơn; page rỗng làm số slot scan kế tiếp tăng. Mặc định scan budget là 10.000 slot. [MT5 RPC](../../app/providers/mt5.py#L269), [count scan budget](../../app/core/config.py#L33)
5. Deadline MT5 mặc định là 15 giây và bao gồm chờ `_rpc_lock`, `writer.drain`, chờ future phản hồi, cùng các lần ngủ 200 ms/retry khi trạng thái là `LOADING`. `TimeoutError` được đổi thành `ProviderUnavailableError(retryable=True, failure_reason="INVALID_RESPONSE")`. [Timeout/error mapping](../../app/providers/mt5.py#L269)
6. Provider error thoát khỏi count service; service không trả các candle đã gộp trước lỗi. HTTP handler trả 503 `PROVIDER_UNAVAILABLE` với body đã sanitize. Handler không trả trường `retryable` trong JSON. [Error handler](../../app/api/errors.py#L146)

Provider protocol chỉ trả `list[Candle]`, không có trạng thái `history exhausted` hoặc biên lịch sử xác nhận. API contract cũng cho phép partial do gap/scan budget và không có cursor/partial metadata. Vì vậy, empty `OK` page không đủ để kết luận đã hết lịch sử. [Provider protocol](../../app/domain/candles.py#L62), [API behavior](../../app/api/routes_candles.py#L164)

## Replay cô lập

Lệnh lặp lại:

```bash
uv run pytest -q -s tests/unit/test_sign_811_replay.py
```

Input cố định: `XAU/USD`, provider `XAUUSD`, timeframe `1d`, count 75 backward, `to=2007-08-13T21:00:00Z`, clock cố định năm 2026, scan budget 10.000. Fixture tạo 75 open D1 theo `BrokerCandleSchedule`; DB chứa 24 open gần cutoff; peer MT5 trả 75, 45 hoặc 0 bar, hoặc không trả lời ở page thứ hai. Bar raw được đổi từ broker wall time sang UTC bằng đúng adapter hiện hành.

| Đối chứng | Cache | DB fixture | MT5/RATES | Mong đợi và kết quả thực tế |
|---|---:|---|---|---|
| Đủ dữ liệu | Miss, 0.005 ms | 24 rows; repository read 0.004 ms, service DB stage 0.006 ms | 1 RPC trả 75 bars; reply 0.229 ms, adapter call 1.305 ms, service provider stage 1.687 ms | **Mong đợi:** đủ 75 open phân biệt theo thứ tự, dừng ở `target`. **Thực tế:** 75 open tăng dần, `stop_reason=target`; bounds `2007-05-30T21:00Z`–`2007-08-12T21:00Z`. |
| Thiếu, có 45 bar | Miss, 0.004 ms | 24 rows ở page đầu, 15 page sau rỗng; tổng repository read 0.038 ms, service DB stage 0.062 ms | 16 RPC; page đầu trả 45 bars trong 0.188 ms; 15 page rỗng; provider stage 3.741 ms | **Mong đợi:** trả phần còn lại có sẵn đúng thứ tự, không trùng; không timeout chỉ vì chưa đủ 75. **Thực tế:** 24 DB open trùng 24 trong 45 MT5 open, còn **45 unique**; trả đủ 45 theo thứ tự, không trùng; `stop_reason=scan_budget`. Bounds `2007-06-29T21:00Z`–`2007-08-12T21:00Z`. |
| Page rỗng, chưa xác nhận hết lịch sử | Miss, 0.003 ms | 24 rows, 14 page sau rỗng; repository read 0.033 ms, service DB stage 0.054 ms | 15 RPC đều trả `OK`/0 bar; provider stage 2.478 ms | **Mong đợi:** giữ 24 rows, không đánh dấu hết lịch sử chỉ từ page rỗng; tiếp tục đến điều kiện dừng. **Thực tế:** trả 24 DB rows, bounds `2007-07-20T21:00Z`–`2007-08-12T21:00Z`; scan 10.000 slot đến `scan_budget`, không xác nhận exhausted. Query cuối lùi tới 1980. |
| Timeout sau page partial | Miss, 0.003 ms | Page đầu đọc 24 rows, page thứ hai đọc 0; repository read 0.005 ms, service DB stage 0.007 ms | Page đầu trả 45 bars trong 0.153 ms; page hai không trả lời đến timeout mô phỏng 50 ms; provider stage 51.375 ms | **Mong đợi:** lỗi provider có thể retry, không báo hết lịch sử và không trả thành công phần partial. **Thực tế:** adapter ném `INVALID_RESPONSE`, `retryable=True`; service không trả `CandleResult` dù đã gộp 45 unique rows trong bounds `2007-06-29T21:00Z`–`2007-08-12T21:00Z`; HTTP handler ánh xạ loại lỗi này thành 503. |

Trong đối chứng page rỗng, 15 phản hồi RATES trên peer localhost đều là `OK` với 0 bar. Thời gian từng reply theo thứ tự request #1–#15 là **0.030, 0.028, 0.028, 0.027, 0.037, 0.028, 0.028, 0.028, 0.027, 0.029, 0.031, 0.031, 0.028, 0.028, 0.028 ms**. Đây là thời gian phản hồi của fixture localhost, không phải latency MT5 thật. Cache/DB/provider stage cho đối chứng này lần lượt là 0.003/0.054/2.478 ms; adapter tổng cộng 15 RPC.

Khoảng query đầu tiên của adapter trong replay là broker wall `2007-05-31 00:00`–`2007-08-14 00:00`, tương ứng UTC `[2007-05-30T21:00Z, 2007-08-13T21:00Z)`. Trong timeout control, RPC thứ hai là broker wall `2007-05-01 00:00`–`2007-05-31 00:00`; fake peer không trả lời tại đây. Đây là điều kiện do test đặt, không phải bằng chứng RPC thứ hai của incident thật đã timeout.

`candle_count_completed.returned_rows=45` trong timeout control là số đã gộp trước khi exception thoát, không phải số candle gửi trong HTTP response. Log còn ghi `provider_call_count=1` dù adapter đã được gọi 2 lần: bộ đếm chỉ tăng sau khi `_load_page` trả thành công. `persisted_rows=24` trong case này đến từ page đầu; DB page thứ hai trả 0 row. Cache lookup không được log hiện tại; các số cache trong bảng do test đo trực tiếp. Các thời lượng là đo cục bộ trong lần chạy lặp lại trên task branch `56a3721`; chỉ fixture/replay code và báo cáo được thêm ở nhánh này, còn source sản phẩm được khảo sát là revision `0806bd0`.

## Đối chiếu yêu cầu và giới hạn

- **SIGN-121 AC-3:** local control xác nhận partial trả đúng thứ tự, không trùng khi các RATES còn lại phản hồi. Khi lỗi provider xảy ra sau partial, API giữ all-or-error và trả 503; chưa kiểm tra UI có giữ nến cũ hoặc retry giữ context hay không.
- **SIGN-121 AC-5:** provider error được phân biệt với partial/empty trong backend và ánh xạ 503. Adapter đánh dấu exception retryable nội bộ, nhưng response body không phơi bày cờ này.
- **Exhaustion thật:** chưa xác minh được. Provider interface không có exhaustion marker; empty pages trong test chỉ tạo `scan_budget`. Không suy exhaustion từ timeout, empty page đơn lẻ hoặc scan budget.
- **Incident SIGN-807:** Jira ghi DB 24 rows, MT5 quan sát 45 bars và 4 response 503 khoảng 15 giây. Không có timestamp thô để tính overlap thật, số unique sau chuẩn hóa, hay RATES count/status mỗi request. Replay chứng minh 24+45 có thể chỉ là 45 unique nếu overlap đủ 24; không khẳng định overlap thực tế như vậy.
- **Version:** source khảo sát là `0806bd0…`; build được báo là UI. Chưa ghép được MDG runtime revision với request ID. Chưa thể quy kết lỗi cho code hiện hành hay thay đổi sau build báo lỗi.
- **SIGN-573:** issue này đang Closed và nói về chart retry/cutoff; không dùng làm nguyên nhân cho lỗi provider 503 của SIGN-811.

## Phạm vi ảnh hưởng và đề xuất tiếp theo

Theo mã, rủi ro nằm ở backward count request của provider MT5 khi cache/DB không đạt count và một RPC RATES trong quá trình lùi lịch sử không hoàn tất trong deadline. Khi đó, toàn bộ count request lỗi dù đã có partial rows. Chưa có bằng chứng để kết luận tác động tới provider khác, timeframe khác, hay các request đủ cache/DB.

Coordinator/MT5 operator cần cung cấp trace đã loại dữ liệu riêng cho đúng request ID được nêu trong SIGN-807, gồm:

1. MDG request query thực tế (`symbol`, `timeframe`, `to`, `count`), mapping `assetId=5` tại revision/runtime đó, thời điểm vào/ra route và MDG image/commit chạy cùng build báo lỗi.
2. `candle_count_completed` và `provider_request_failed` theo cùng request ID, nếu có; cần phân biệt thời gian chờ lock với thời gian sau khi gửi RATES.
3. Với từng RATES: thời điểm gửi/nhận, native start/end, status/error, `CopyRates` return/error, số bar, first/last `timeRaw`, và trạng thái history synchronization/LOADING. Không cần OHLC, token hoặc dữ liệu tài khoản.
4. Danh sách `openTime` của 24 DB rows và 45 MT5 bars sau chuẩn hóa UTC để tính overlap, unique count và kiểm tra thứ tự.

Sau khi có trace, lặp lại cùng bốn đối chứng bằng fixture chứa chính các openTime đã được scrub: đủ 75; partial 24+45; empty có bằng chứng boundary; và không phản hồi/LOADING đến deadline. Nếu không có marker exhaustion từ MT5, cần ghi rõ bên vận hành cung cấp giới hạn lịch sử đã xác nhận. Chỉ khi đó mới chọn bước xử lý tiếp theo. Thay đổi xử lý partial-on-error hoặc hợp đồng API cần quyết định riêng; không thuộc scope điều tra này.

## Kiểm tra cục bộ

- `uv sync --locked` — hoàn tất; 94 packages resolved, 92 checked.
- `uv run pytest -q -s tests/unit/test_sign_811_replay.py` trên task branch `56a3721` — 4 passed, 1 dependency deprecation warning; log in ra 15 RATES reply timings của empty-page control ở trên. Replay dùng timeout 50 ms chỉ để làm nhanh đối chứng no-response; mặc định production là 15 giây.
- Existing count/MT5/API controls — 6 passed, gồm partial result, empty-page expansion, provider-failure diagnostics, late RPC reply và HTTP 503 sanitization.
- `uv run ruff check .` — passed.
- `uv run ruff format --check .` — passed; 171 files formatted.
- `uv run mypy app` — passed; 68 source files.
- `uv run pytest -q` — 689 passed, 54 skipped, 42 dependency deprecation warnings. Các PostgreSQL integration tests bị skip cục bộ vì `TEST_DATABASE_URL` không được cấu hình.
- MDG dev CI tại head `1e401d565c917c7fecdd5792654d7aa3dbc4633e` — `check` passed, gồm kiểm tra runtime image với database cô lập; publish và deploy bị skip. [Run 49120506376](https://github.com/dgminhtam/signapse-mdg/actions/runs/49120506376).
- Chưa chạy QA Retest; chưa sửa product code/API hoặc dữ liệu dùng chung.
