# SIGN-811 — Điều tra timeout khi tải XAU/USD D1

## Kết luận

Mã hiện hành xác định điểm chờ timeout ở adapter MT5: `MT5Provider.fetch_candles` chờ khóa RPC, gửi `RATES`, rồi chờ phản hồi cuối cùng hoặc lặp lại khi MT5 trả `LOADING`. Một deadline 15 giây bao trùm toàn bộ các bước này. Đọc cache và DB diễn ra trước lời gọi adapter.

Phép replay cô lập phân biệt được dữ liệu thiếu với provider không phản hồi: 45 bar MT5 được trả đúng giờ tạo một kết quả partial có thứ tự và không trùng; nếu page RATES cũ hơn không phản hồi sau page đó, request thất bại với provider error có `retryable=True`. Route `/v1/candles` chuyển lỗi này thành HTTP 503. Vì vậy, riêng việc nhận ít hơn 75 bar không làm adapter timeout; một lời gọi RATES đang chờ (hoặc chờ lấy RPC lock) mới làm request lỗi. Trong đường đi hiện hành, count service yêu cầu đủ 75 open phân biệt; adapter không chờ đủ 75 ở một RPC.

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

| Đối chứng | Biên query và dữ liệu | Cache và DB | Adapter `fetch_candles` | MT5/RATES và kết quả |
|---|---|---|---|---|
| Đủ dữ liệu | Query `[2007-05-30T21:00Z, 2007-08-13T21:00Z)`; MT5 trả 75 open đến `2007-08-12T21:00Z`. **Mong đợi/thực tế:** trả 75 open phân biệt, tăng dần; dừng `target`. | Cache miss 0.005 ms. DB đọc 24 rows; repository 0.004 ms, service DB stage 0.007 ms. | 1 call, 1.343 ms; service provider stage 1.715 ms. | 1 RATES trả 75 bars trong 0.229 ms; tổng 75 unique, bounds `2007-05-30T21:00Z`–`2007-08-12T21:00Z`. |
| Thiếu, có 45 bar | Cùng query bounds; DB 24 open đều nằm trong 45 MT5 open. **Mong đợi:** trả phần còn lại có sẵn đúng thứ tự, không trùng và không timeout chỉ vì thiếu 75. **Thực tế:** 45 unique (không phải 69), trả đúng thứ tự; dừng `scan_budget` sau 10.000 slot. Bounds trả `2007-06-29T21:00Z`–`2007-08-12T21:00Z`. Đây là fixture có đúng 45 bar trước biên giả lập; các page cũ rỗng không được xem là tín hiệu exhaustion. | Cache miss 0.004 ms. DB đọc `[24, 0 × 15]`; tổng repository 0.039 ms, service DB stage 0.061 ms. | 16 calls; từng call được ghi ở phần thời lượng dưới. Service provider stage tổng 3.706 ms. | 16 RATES: page đầu 45 bar trong 0.150 ms, 15 page tiếp theo `OK`/0 bar; thời gian từng reply được ghi dưới. Có 45 unique. |
| Page rỗng, chưa xác nhận hết lịch sử | Cùng query bounds; broker fixture không trả bar nào. **Mong đợi:** giữ DB rows, không kết luận hết lịch sử chỉ từ page rỗng. **Thực tế:** trả 24 DB rows, bounds `2007-07-20T21:00Z`–`2007-08-12T21:00Z`; dừng `scan_budget` sau 10.000 slot, query cuối lùi tới 1980. | Cache miss 0.003 ms. DB đọc `[24, 0 × 14]`; repository 0.035 ms, service DB stage 0.055 ms. | 15 calls; từng call được ghi ở phần thời lượng dưới. Service provider stage tổng 2.672 ms. | 15 RATES `OK`/0 bar; thời gian từng reply được ghi dưới. Không có exhaustion marker. |
| Timeout sau page partial | Cùng query bounds. DB page đầu có 24 rows; page cũ hơn bắt đầu tại broker wall `2007-05-01 00:00`–`2007-05-31 00:00`. **Mong đợi:** lỗi retryable, không báo exhaustion và không trả thành công phần partial. **Thực tế:** adapter ném `INVALID_RESPONSE`, `retryable=True`; service không trả `CandleResult` dù trước lỗi đã gộp 45 unique open trong bounds `2007-06-29T21:00Z`–`2007-08-12T21:00Z`; route trả 503. | Cache miss 0.003 ms. DB đọc `[24, 0]`; repository 0.005 ms, service DB stage 0.007 ms. | 2 calls: 0.848 ms và 50.378 ms; service provider stage tổng 51.452 ms. Timeout fixture là 50 ms. | RATES #1 trả 45 bars trong 0.146 ms; #2 không trả lời trong 50 ms giả lập. Chỉ reply đầu thành công. |

Thời lượng từng adapter call, theo thứ tự gọi, là: đủ `[1.343]` ms; partial `[0.852, 0.181, 0.153, 0.153, 0.164, 0.159, 0.178, 0.182, 0.175, 0.175, 0.179, 0.183, 0.175, 0.188, 0.173, 0.174]` ms; page rỗng `[0.198, 0.155, 0.158, 0.150, 0.175, 0.213, 0.175, 0.172, 0.174, 0.178, 0.201, 0.173, 0.173, 0.173, 0.173]` ms; timeout `[0.848, 50.378]` ms. Đây là duration của từng lần gọi `fetch_candles`, không phải chỉ số latency của MT5.

Thời gian từng RATES reply trên peer localhost: đủ `[0.229]` ms; partial `[0.150, 0.034, 0.029, 0.029, 0.029, 0.029, 0.032, 0.031, 0.031, 0.031, 0.032, 0.031, 0.031, 0.035, 0.031, 0.030]` ms; page rỗng `[0.035, 0.028, 0.035, 0.028, 0.031, 0.032, 0.031, 0.030, 0.031, 0.032, 0.030, 0.031, 0.030, 0.030, 0.030]` ms; timeout `[0.146, không có reply trong 50 ms]`. Các thời lượng là fixture localhost trong lần chạy này, không phải latency MT5 thật. Service stage theo thứ tự calendar/DB/provider là đủ `0.791/0.007/1.715`, partial `13.524/0.061/3.706`, page rỗng `13.695/0.055/2.672`, timeout `0.436/0.007/51.452` ms. Page rỗng không xác nhận exhaustion: cùng một `OK`/0 bar có thể là biên thật hoặc thiếu dữ liệu chưa giải thích, và API không có trạng thái để phân biệt.

Khoảng query đầu tiên của adapter trong replay là broker wall `2007-05-31 00:00`–`2007-08-14 00:00`, tương ứng UTC `[2007-05-30T21:00Z, 2007-08-13T21:00Z)`. Trong timeout control, RPC thứ hai là broker wall `2007-05-01 00:00`–`2007-05-31 00:00`; fake peer không trả lời tại đây. Đây là điều kiện do test đặt, không phải bằng chứng RPC thứ hai của incident thật đã timeout.

`candle_count_completed.returned_rows=45` trong timeout control là số đã gộp trước khi exception thoát, không phải số candle gửi trong HTTP response. Log còn ghi `provider_call_count=1` dù adapter đã được gọi 2 lần: bộ đếm chỉ tăng sau khi `_load_page` trả thành công. `persisted_rows=24` trong case này đến từ page đầu; DB page thứ hai trả 0 row. Cache lookup không được log hiện tại; các số cache trong bảng do test đo trực tiếp. Thời lượng trên được ghi trong lần chạy replay ở task branch revision `86286f99abf094d3d7d9513a983246e448d4022c`; chỉ fixture/replay code và báo cáo được thêm ở nhánh này, còn source sản phẩm được khảo sát là revision `0806bd048ba8d82a1ca4bcf34ecde951f40a2f16`.

## Giả thuyết incident và phép phân biệt

| Hạng | Giả thuyết | Dấu hiệu phân biệt dự đoán | Kết quả hiện có |
|---|---|---|---|
| 1 | Sau page trả partial, một RATES cũ hơn bị MT5 giữ pending hoặc liên tục trả `LOADING` đến deadline. | Trace cùng request ID có RATES đã gửi nhưng không có kết quả `OK` cuối cùng trước 15 giây, hoặc có các lần `LOADING` lặp lại. | Replay đặt peer không trả lời ở RATES thứ hai: adapter hết timeout 50 ms và service ném `INVALID_RESPONSE`, `retryable=True`. Route code và API control hiện có xác nhận lỗi được ánh xạ thành 503. Điều này chứng minh đường lỗi có thể xảy ra, không chứng minh incident đã kẹt ở RATES thứ hai. |
| 2 | Deadline hết khi chờ `_rpc_lock`, trước khi call phát RATES. | Không có frame RATES cho call bị lỗi; một call khác giữ lock trong khoảng chờ. | Mã đặt cả việc lấy lock và chờ provider dưới cùng deadline 15 giây. Replay không tạo lock contention; incident thiếu dấu mốc chờ lock và thời điểm gửi RATES. |
| 3 | Query, mapping asset hoặc chuẩn hóa giờ broker khác fixture làm số open phân biệt thấp hơn 75 và phát sinh thêm page. | Query runtime cùng mapping và tập openTime đã chuẩn hóa cho thấy page/overlap khác giả lập. | Fixture 24 DB + 45 MT5 cố ý chồng 24 open nên chỉ có 45 unique. Bug chỉ ghi tổng số 24/45, không có openTime hoặc query thô; overlap incident chưa biết. |
| 4 | MT5 đã tới biên lịch sử thật sau 45 bar. | Cần tín hiệu/biên kết thúc lịch sử được vận hành xác nhận; các page cuối trả nhanh và count scan dừng partial thay vì timeout. | Adapter không có exhaustion marker. Replay `OK`/0 bar trả 24 DB rows rồi dừng `scan_budget`; không phát sinh 503 và cũng không xác nhận hết lịch sử. |

Chưa có phép kiểm nào trong hồ sơ phân biệt được nguyên nhân của bốn timeout live. Kết luận chỉ xác định vị trí deadline trong mã và hành vi của đối chứng cô lập; cần trace runtime để chọn giữa giả thuyết 1, 2 và sai khác đầu vào ở giả thuyết 3.

## Đối chiếu yêu cầu và giới hạn

- **SIGN-121 AC-3:** local control xác nhận partial trả đúng thứ tự, không trùng khi các RATES còn lại phản hồi. Khi lỗi provider xảy ra sau partial, API giữ all-or-error và trả 503; chưa kiểm tra UI có giữ nến cũ hoặc retry giữ context hay không.
- **SIGN-121 AC-5 (UI): chưa xác minh.** AC-5 yêu cầu phân biệt initial loading, không có nến, lỗi và thiếu quyền; retry giữ context; lỗi hoặc độ trễ annotation/calendar không làm mất nến hợp lệ. Replay xác nhận exception provider là retryable; mã route và API control hiện có xác nhận lỗi ánh xạ thành 503. Các kiểm tra này không đánh giá trạng thái UI, giữ context hay nến. Response body cũng không phơi bày cờ `retryable`.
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
- `uv run pytest -q -s tests/unit/test_sign_811_replay.py` trên task branch `86286f99abf094d3d7d9513a983246e448d4022c` — 4 passed, 1 NumPy dependency deprecation warning. Log ghi cache/DB/adapter/service/RATES cho đủ bốn control; timeout 50 ms chỉ để làm nhanh đối chứng no-response, trong khi mặc định production là 15 giây.
- Cùng lệnh replay chạy lại trên working tree dựa trên task branch head `e66fa2bde86dcfc8ab1129b32a16c41fec773fa6`, sau khi rà soát — 4 passed, 1 warning trong 0.54 giây. Kết quả lặp lại bốn outcome trước đó; đây không phải kiểm tra runtime incident, exhaustion thật hoặc lock contention.
- Existing count/MT5/API controls — 6 passed, gồm partial result, empty-page expansion, provider-failure diagnostics, late RPC reply và HTTP 503 sanitization.
- `uv run ruff check .` — passed.
- `uv run ruff format --check .` — passed; 171 files already formatted.
- `uv run mypy app` — passed; 68 source files.
- `env -u DATABASE_URL -u TEST_DATABASE_URL uv run pytest -q` — 689 passed, 54 skipped, 42 dependency deprecation warnings. Hai biến DB được unset để không truy cập DB dùng chung; PostgreSQL integration tests skip cục bộ và được chạy trong CI cô lập.
- MDG CI tại pre-review head `86286f99abf094d3d7d9513a983246e448d4022c` — `check` passed: lint, format, mypy, pytest và kiểm tra runtime image với DB cô lập; deploy và publish bị skip. [Run 49131079393](https://github.com/dgminhtam/signapse-mdg/actions/runs/49131079393). Handoff Jira ghi nhận CI exact-head sau cập nhật báo cáo.
- Chưa chạy QA Retest; chưa sửa product code/API hoặc dữ liệu dùng chung.
