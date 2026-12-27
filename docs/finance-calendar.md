# Thử nghiệm Finance Calendar trong một tháng

## Phạm vi đã xác minh ngày 12/12/2026

Đối chiếu [trang chủ](https://www.financecalendar.com/), [reference](https://www.financecalendar.com/api/reference/),
[OpenAPI của nhà cung cấp](https://github.com/awarenessdays/financecalendar-api/blob/main/openapi.json),
[CLI và Python](https://www.financecalendar.com/api/cli/), [giá](https://www.financecalendar.com/pricing/?billing_interval=month)
và [điều khoản](https://www.financecalendar.com/api/terms/). SDK 0.1.11 dùng HTTP đồng bộ,
xem [ADR 0006](adr/0006-finance-calendar.md).

GET [sample](https://www.financecalendar.com/wp-json/fc/v1/sample) trả 3 mẫu cố định
chụp ngày 09/12. Hai mẫu CPI đã rút gọn trong tests/finance_calendar_sample.json,
giữ credit BLS và bỏ danh sách dự báo phụ. Mẫu thứ ba là FOMC.
GET /calendar thiếu key trả 401. Chưa xác minh response Build, số trang thực,
độ trễ hoặc mức phủ của tài khoản. Sample không phải feed live.
Build Monthly 9,99 USD cho phép sản phẩm phục vụ khách hàng theo điều khoản nguồn,
tối đa ba key chung 100.000 request/ngày UTC, không có trần tháng riêng.

## Cấu hình và smoke test

Dùng secret manager hoặc file .env riêng ngoài Git. Mỗi môi trường dùng một key.
Không truyền key trên command line, query string, ảnh chụp hoặc log.
Giữ DATABASE_URL PostgreSQL đã cấu hình. Chạy migration trước khi khởi động bản mới.

```dotenv
# Development
ECONOMIC_CALENDAR_PROVIDER=finance_calendar
FINANCE_CALENDAR_BASE_URL=https://www.financecalendar.com/wp-json/fc/v1
FINANCE_CALENDAR_API_KEY=
ECONOMIC_CALENDAR_POLL_SECONDS=900
FINANCE_CALENDAR_LOOKAHEAD_DAYS=30
# Production dùng key khác và ECONOMIC_CALENDAR_POLL_SECONDS=60
```

Dòng key trống là chỗ để inject secret. Khi chọn Finance Calendar, thiếu key sẽ lỗi
kể cả khi poll bằng 0. Chỉ dùng base URL HTTPS của nguồn tin cậy vì adapter gửi X-API-Key.
PROVIDER_HTTP_TIMEOUT_SECONDS mặc định 5 giây mỗi lần gọi, dùng chung cho các provider.
Mặc định mt5, poll 300 giây. Poll 0 tắt job, giữ GET theo nguồn đã chọn.
MT5_ENABLED điều khiển quote/candle riêng. Nếu cần quote MT5, giữ token và listener
9001. Nếu không cần, dùng MT5_ENABLED=false và không bật overlay deploy/mt5-compose.yml
(overlay ép bật quote). Finance Calendar không mở cổng 9002.
Chỉ chạy **một scheduler** cho mỗi DB. Các replica chỉ đọc đặt poll 0.
Cron chạy ngay lúc startup, đợi hết lượt rồi ngủ theo interval.
Cron và refresh service chặn chạy chồng trong tiến trình, không có khóa liên replica.

1. Dùng DB Dev biệt lập, không trỏ TEST_DATABASE_URL vào DB thật vì pytest hạ schema.
   Chạy `uv run alembic upgrade head`, kiểm tra `uv run alembic current` có 20261212_0022.
   Migration chỉ thêm hai cột nullable, không backfill.
2. Chạy `uv run uvicorn app.main:app`. Kiểm tra log finance_calendar_request (status 200),
   finance_calendar_batch, economic_calendar_upsert và economic_calendar_refresh_completed.
   Kiểm tra cronjob_failed riêng cho economic-calendar-refresh. Health không chứng minh sync.
3. Đối chiếu SQL dưới đây với GET, dùng from/to đúng ngày UTC hiện hành. Ví dụ cho ngày 12/12
   `GET /v1/economic-calendar?from=2026-12-10T00:00:00Z&to=2026-12-19T00:00:00Z&types=FOREX&limit=5000`.
   Đợi thêm một lượt, kiểm tra key, lastSeenAt và lastChangedAt. GET không gây request nguồn.
   Kiểm tra /openapi.json và revision sau deploy trước khi bàn giao live.

```sql
SELECT external_event_id, scheduled_at, actual, first_actual_seen_at,
       first_seen_at, last_seen_at, last_changed_at, provenance->>'series_code' AS series
FROM economic_calendar_events
WHERE external_event_id LIKE 'fc:%'
ORDER BY last_seen_at DESC, scheduled_at LIMIT 50;
```

## Mapping và giới hạn

| MDG | Finance Calendar v1 và cách xử lý |
| --- | --- |
| key | FOREX:fc: hoặc CRYPTO:fc: cộng id ổn định của event. Giữ source_id, native_id nếu có để điều tra. |
| type | FOREX cho economic-indicators, central-banks-monetary-policy và central-bank-speeches. CRYPTO cho sự kiện có đúng một ticker BTC hoặc ETH trong assets. Không tự gán impact. |
| scheduledAt | release_at_utc có offset, đổi UTC, giữ giây. Bỏ ngày không giờ, khoảng giờ, tháng ước tính. |
| name | name ngắn từ nguồn. |
| currency | Crypto lấy ticker từ assets[].symbol. Macro suy từ country theo bảng CURRENCIES trong adapter, ví dụ US → USD, EU → EUR, GB → GBP. Không biết trả null. |
| impact | high, medium, low thành HIGH, MEDIUM, LOW. Khác trả null. |
| forecast | consensus, có thể là ước tính của provider. Không chọn bừa trong forecasts đa chỉ số. |
| previous | prior theo vintage hiện có, không đảm bảo là số công bố đầu tiên. Nếu có cặp điều chỉnh rõ ràng lấy previous_value. |
| revision | value của publisher_reported_revisions khớp chỉ số và kỳ prior, hoặc prior được đánh dấu revised_prior với bằng chứng tương ứng. Khi chỉ có số đã sửa, giữ previous cũ hoặc null. Không dùng revision_count hay lịch sử lần crawl. |
| actual | actual có bằng chứng từ nguồn. Không suy từ thời gian hoặc bài viết. |
| actualBetterWorse, revisionBetterWorse | null, thiếu đánh giá có căn cứ cho từng chỉ số. |
| description, newsUrl | null. source_url và trang preview không phải URL bài tin. |

Giữ chuỗi số, dấu âm, zero và đơn vị theo data_quality.fields hoặc unit chung
(ví dụ 3.7% y/y, 0K, -25 bps). Không quy đổi thang đo. Null ở lần đọc sau giữ số đã lưu.
Các mốc firstSeenAt, lastSeenAt, lastChangedAt do DB quản lý. first_actual_seen_at
ghi lần nhận trang có Actual đầu tiên trong một lượt commit thành công.
List và changes cũ ẩn kỳ đã hủy. Lifecycle giữ bản ghi CANCELLED theo key, kể cả khi
nguồn xác nhận hủy không kèm giờ nhưng ID xác định duy nhất một kỳ đã lưu. Nếu kỳ
biến mất, đổi ID chưa xác minh hoặc mất giờ, không tự hủy. Hàng cũ có thể vẫn còn.
Cửa sổ ngắn cũng có thể bỏ lỡ revision muộn. Khi không có phân loại, impact là null.

## Request, quota và phục hồi

Ngày D theo UTC, giữ [D−2 00:00, D+N 00:00). N mặc định 30 (1–89), MT5 vẫn 7. GET /calendar dùng from=D−3, to=D+N
để bao ngày địa phương ở biên, lọc lại theo instant. Tối đa 500 dòng/trang, offset
tăng theo count đến total. Từ chối batch rỗng, count sai, đổi total, trùng id,
sai khoảng trả về, thiếu attribution, JSON lỗi hoặc vượt 10 trang. Offset không bảo đảm
snapshot bất biến khi nội dung đổi mà total giữ nguyên. Lượt tiếp theo đọc lại toàn bộ.
Chỉ upsert sau khi đủ trang, cùng một transaction. Không xóa khi nguồn lỗi.

- Timeout/network/408/5xx tối đa 3 lần mỗi trang, chờ 0,5 rồi 1 giây, tôn trọng
  Retry-After (giây hoặc HTTP date). Nếu chờ quá 5 giây, để lượt cron sau xử lý.
- 401/402/403 kiểm tra key, quyền và thanh toán. Nghỉ ít nhất một giờ.
  429 nghỉ ít nhất 60 giây hoặc lâu hơn theo Retry-After. Cooldown nằm trong bộ nhớ.
  Khi hết quota tắt poll tới lúc reset, không xoay key để vượt hạn mức.
- Một trang, không retry, mỗi ngày khoảng 1.440 Prod và 96 Dev, tổng 1.536 (1,536%).
  Hai trang mỗi lượt là 3.072. Trần tính theo lịch 10 trang × 3 lần × 1.536 = 46.080.
  Chưa tính restart, gọi tay, key thứ ba. Thời gian chạy job làm giảm số lượt định kỳ.
- Xem usage tài khoản hoặc GET /keys/me với cùng X-API-Key qua client bảo mật.
  Hạn mức chung reset 00:00 UTC. Paid tính request được chấp nhận, kể cả một số lỗi.
  429 bị từ chối không trừ thêm. Đếm finance_calendar_request là số lần thử,
  gồm retry và lỗi mạng. Đối chiếu số trừ thực với tài khoản.

## Đối soát dữ liệu Anh

Ngày 15/12/2026, ba series gb-jobs, gb-average-earnings và gb-average-earnings-ex-bonus
được gắn cả vào [bản công bố](https://www.ons.gov.uk/releases/uklabourmarketdecember2026)
và [đánh giá chất lượng](https://www.ons.gov.uk/releases/uklabourmarketstatisticsquarterlyqualityassessmentdecember2026).
Chỉ loại khỏi GET và báo cáo ba ID đã xác minh còn trỏ đúng URL đánh giá chất lượng.
Giữ cả hai bộ trong DB, xem provenance->>'excluded_reason'. Không suy rộng theo tên hoặc giờ.
Khi nguồn sửa URL, lần refresh kế tiếp bỏ đánh dấu.

## Đối soát và chuyển nguồn

Truy vấn chỉ đọc Dev 12/12 ghi nhận 2.035 FOREX MT5, 2.035 ID riêng, 687 có Actual,
128 HIGH, 471 trong cửa sổ đồng bộ. Giờ lịch từ 02/11 đến 18/12 UTC. Còn 1.557
FOREX legacy, 415 CRYPTO, 771 ENERGY và 1.064 METALS. Chưa kiểm Production.
Lặp truy vấn theo môi trường trước chuyển.

```sql
SET TIME ZONE 'UTC';
SELECT calendar_type, split_part(external_event_id, ':', 1) IN ('fc','mt5') AS namespaced,
       external_event_id LIKE 'mt5:%' AS mt5, count(*), count(distinct external_event_id),
       min(scheduled_at), max(scheduled_at), count(actual),
       count(*) FILTER (WHERE scheduled_at >= current_date-2 AND scheduled_at < current_date+7)
FROM economic_calendar_events GROUP BY 1,2,3;
```

1. Snapshot danh sách key và các tham chiếu Backend, tạm dừng ingest/notification trong
   lúc chuyển. MT5 valueId là occurrence, còn FC id là slug công bố. Không có khóa chung.
   Không dùng tên, giờ hoặc series đơn lẻ để hợp nhất. Khi đổi id ở nguồn cần rà lại
   native_id, kỳ, stage và metric thủ công. Một release bundle có thể tương ứng nhiều dòng MT5.
2. Migrate rồi chuyển cấu hình đồng nhất trên mọi replica. Chờ smoke pass trước khi mở
   traffic. GET Finance chỉ thấy FOREX fc: kể cả truy vấn lịch sử. GET mt5 loại fc:
   và giữ legacy. Các type khác vẫn đọc được. Tránh để nhiều phiên bản phục vụ cùng lúc.
3. Trước Production, Backend cần chốt danh sách alias đã xác minh hoặc cách cô lập
   entries cũ theo nguồn và thời điểm chuyển, giữ tham chiếu lịch sử, chống thông báo
   lặp. Nếu chưa giải quyết các entry chồng kỳ thì chưa bật. Không tự động sửa ID.
4. Rollback bằng cách dừng ingest, phục hồi mt5, MT5_TOKEN_FILE, CalendarService và
   poll cũ, restart, kiểm tra refresh và đối soát ngược rồi mới mở ingest.
   Giữ migration và dữ liệu FC. Không rollback binary trước tích hợp vì code cũ
   có thể đọc cả hai nguồn. Không chạy downgrade trên DB có dữ liệu cần giữ.

## Attribution và contract

Hiển thị link rõ ràng tới [FinanceCalendar.com](https://www.financecalendar.com/)
gần dữ liệu hoặc trang credits. Giữ link publisher, attribution, licence URL, toàn bộ
notice, nhãn adaptation và source_rights. Quyền sử dụng phải xét theo từng publisher.
MDG lưu attribution và metadata nguồn trong provenance JSONB, gồm cả evidence khi có.
GET hiện tại không truyền chúng. Trước khi hiển thị cho khách hàng, thống nhất với
Backend và Frontend về trang credits hoặc API metadata bổ sung theo key, có kiểm thử
notice theo từng nguồn. Cân nhắc thêm status, time precision, metric, vintage, stale
và thông tin hủy ở cùng API bổ sung. Chưa thay đổi schema response hiện tại.

## Đánh giá sau tháng thử

Lưu JSONL của MDG theo môi trường và ngày UTC. Chạy trên DB đã migrate với quyền đọc.

```sh
uv run python -m scripts.finance_calendar_report 2026-12-12 2027-01-12 --series us-cpi fomc --logs mdg.jsonl --expected high.txt
```

Ngày cuối loại trừ. Bỏ --logs hoặc --expected nếu chưa có đầu vào tương ứng.
Xem events để chọn đúng series_code, bổ sung NFP, GDP theo stage, PCE, thất nghiệp Mỹ,
ECB và BOE theo mẫu thực. Đối chiếu lịch chính thức của BLS, BEA, Fed, ECB, BOE với
danh sách sự kiện dự kiến, gồm cả quyết định lãi suất. high.txt mỗi dòng một fc:id
do người kiểm tra xác nhận. Với sự kiện không có ID của nguồn, ghi riêng ngày, kỳ,
chỉ số và đối chiếu thủ công. Báo cáo không phát hiện được sự kiện vắng hoàn toàn
nếu thiếu baseline độc lập.

Coverage dùng các series được chọn đã đến giờ, tính trên snapshot hiện tại. Xem
từng nhóm có công bố số liệu, loại các bài phát biểu và lịch nghỉ. Xem số hàng theo
currency/impact, ID trùng, ứng viên trùng native ID, thiếu HIGH, lỗi HTTP/network,
lượt cron lỗi, request từng ngày, lần thành công cuối. Status 0 là chưa nhận HTTP.
Kiểm tra log batch cho missing_fields và số dòng bỏ qua. Dùng log upsert để phân biệt
mới, thay đổi và không đổi. Tổng hợp hai file log theo ngày để so quota chung.
observed_seconds tính từ scheduledAt hiện lưu tới lần đầu MDG thấy Actual. Xem riêng
late_start, giờ âm, đổi lịch, auction-close và thời gian outage. Poll, mạng và lúc bắt
đầu theo dõi đều tác động. Đây không phải thời gian provider phát dữ liệu hoặc UI hiển thị.
Không có cam kết realtime.

## Webhook Finance Calendar và thông báo cho Backend

MDG có một tiến trình scheduler. BE công khai POST /webhooks/finance-calendar và chuyển
nội dung gốc đến POST /v1/webhooks/finance-calendar trên MDG qua mạng riêng. Giữ nguyên
X-FC-Webhook-Id, X-FC-Webhook-Type, X-FC-Webhook-Timestamp và X-FC-Webhook-Signature.
MDG xác minh HMAC-SHA256 theo [API reference](https://www.financecalendar.com/api/reference/),
cửa sổ 300 giây, tối đa 1 MiB. Chỉ gửi HTTP 204 sau khi lưu receipt hoặc nhận lại delivery cũ.
Không lưu raw payload, signature có thể tái sử dụng hay khóa trong log. Đồng bộ đồng hồ UTC.

1. Migrate 20261213_0023 trước khi chạy MDG mới. Đặt MDG_CALENDAR_NOTIFICATION_SECRET
   bằng cùng một chuỗi ngẫu nhiên riêng (tối thiểu 32 ký tự) trên BE và MDG.
   Chỉ dùng một cặp cho mỗi môi trường. Trong Compose cấp biến cho container BE.
2. Khi BE bật push, BE pause EconomicCalendarSyncJob trong Quartz, giữ các job cảnh báo và
   API manual sync. Kiểm tra POST /webhooks/mdg-calendar từ MDG đến BE qua mạng nội bộ.
   CALENDAR_NOTIFICATION_URL mặc định http://api:8484/webhooks/mdg-calendar.
   Không dùng HTTP ngoài mạng tin cậy. HMAC nội bộ xác thực timestamp.id qua X-MDG-Id,
   X-MDG-Timestamp và X-MDG-Signature. Chỉ chấp nhận HTTP 204.
3. Đăng ký POST /webhooks bằng API key của môi trường, url là HTTPS public của BE với
   path /webhooks/finance-calendar. Đăng ký result.published, consensus.updated,
   schedule.rescheduled, schedule.cancelled, event.added. Giữ secret được trả về một lần
   tại FINANCE_CALENDAR_WEBHOOK_SECRET riêng MDG. Khởi động lại scheduler với cả hai secret.
   Không truyền secret trên URL hoặc dòng lệnh. Các biến push để trống khi không dùng.
4. POST /webhooks/{id}/test, sau đó GET /webhooks kiểm tra last_http_status=204.
   Quan sát calendar_webhook_received, calendar_webhook_processed và
   calendar_backend_notification ở MDG và MDG calendar notification processed ở BE.
   Một webhook.test chạy cả hai chặng dù dữ liệu không đổi. Không giả lập kết quả kinh tế.
5. Khi rollback, gỡ đúng subscription của môi trường, bỏ cả hai secret ở MDG và bỏ
   notification secret ở BE, restart hai phía và resume EconomicCalendarSyncJob nếu đã pause.
   Không downgrade DB có receipt đang xử lý.

MDG gộp delivery đến gần nhau rồi lấy lại /calendar theo cửa sổ hiện hành. Chỉ phát
thông báo khi có insert hoặc thay đổi nội dung thực, kể cả cập nhật từ lần đối soát.
Ghi thông báo trong cùng transaction với upsert. BE đọc snapshot đã commit từ GET hiện tại.
Giữ idempotency theo key khi gửi lại. Hai worker độc lập xử lý receipt và callback,
retry sau 1, 2, 4 giây tăng dần tới 60 giây, khôi phục khi restart. Không chạy đồng thời
nhiều scheduler cho cùng DB. Bảng calendar_deliveries chứa hash ID, loại và mốc xử lý.
Với receipt nguồn, delivered_at là lúc kết thúc xử lý nội bộ. Với calendar.changed
và calendar.test, đó là lúc nhận xác nhận của BE. Đếm delivered_at IS NULL khi điều tra
backlog và kiểm tra calendar_push_retry. Hiện chưa tự dọn lịch sử receipt.

Khi bật webhook, FINANCE_CALENDAR_CHANGE_PROBE_SECONDS mặc định 60, đặt 0 để tắt.
MDG hỏi /changes với limit=1 từ đầu lần lấy snapshot thành công trước. Chỉ dùng total
để quyết định đọc lại toàn cửa sổ. Không tiêu thụ từng change, không advance cursor.
Poll đầy đủ 900 giây vẫn đối soát. Khoảng 1.440 probe và 96 lượt đầy đủ mỗi ngày Dev
cộng số batch do webhook, thay đổi, retry và pagination. BE không chạy polling ở chế độ push.

Độ trễ sau thông báo còn phụ thuộc nguồn, HTTP và commit. Không cam kết realtime.
Không tự xóa dữ liệu khi thay đổi nằm ngoài cửa sổ hoặc khi sự kiện biến mất.

## Kiểm tra đồng bộ Alert

Sau migration 0025, coverage bắt đầu ở UNKNOWN. Lượt đang chạy là IN_PROGRESS.
Lỗi tải hoặc lỗi ghi trả FAILED nếu ghi được trạng thái lỗi. Khi worker dừng giữa
chừng, IN_PROGRESS vẫn chặn kết luận âm. INCOMPLETE cho biết còn dữ liệu chưa đối
soát, ví dụ một kỳ đang hoạt động trong cửa sổ bị mất hoặc có giờ chưa xác định.
Các trạng thái này giữ mốc thành công cũ để điều tra. Chỉ SUCCESS sau khi đối soát
đủ mới xác nhận cửa sổ mới. Không lấy kết quả probe hoặc thời điểm webhook thay thế.

SIGN-980 đo 120 khoảng refresh trên DEV, p50 901,692 giây và max 903,160 giây.
Mặc định ECONOMIC_CALENDAR_STALE_AFTER_SECONDS là 1807 (làm tròn lên hai lần max).
Đo lại khi thay đổi nhịp poll, quota hoặc nguồn. Đúng lúc freshUntil thì đã stale.

Đọc [quy tắc checkpoint](spec.md#phục-hồi-lịch-cho-alert) và OpenAPI của đúng build.
Khi kiểm tra DEV, đọc lifecycle từ 0, lặp một trang rồi đọc tiếp đến hasMore=false.
So cursor đã áp dụng với asOfCursor và kiểm tra lại coverage. Với dữ liệu chưa chắc
chắn, kiểm tra lần refresh kế tiếp, đối chiếu kỳ thiếu và giờ nguồn trong cửa sổ.
Không sửa timestamp, tự ghép key hoặc gửi webhook giả để ép SUCCESS.
