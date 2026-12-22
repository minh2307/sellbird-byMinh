# Codex Prompt — Triển Khai Hệ Thống Gửi Email 1 & Email 2 (EGlobalTelcare RPM · Giờ Mỹ California)

Copy nguyên khối prompt dưới đây đưa vào Codex để triển khai phần gửi email tự động trong `sellbird`:

---

```text
Hãy triển khai hoàn chỉnh pipeline gửi Email 1 (cold outreach cá nhân hóa gắn ?rid= riêng) và Email 2 (follow-up gửi PDF sáng hôm sau theo giờ Mỹ California) cho EGlobalTelcare trong repository /home/nguyen-son-minh/Downloads/MINHDANG/sellbird.

### 1. Tài nguyên & Đường dẫn hiện có (KHÔNG tạo lại web/tracker)
- Danh sách 158 người nhận đã được cấp ID riêng (`rid`) và link gắn `?rid=`:
  - CSV: `/home/nguyen-son-minh/Downloads/MINHDANG/sellbird/data/rpm_email1_leads.csv`
  - JSON: `/home/nguyen-son-minh/Downloads/MINHDANG/sellbird/data/rpm_email1_leads.json`
  - Các cột có sẵn: `rid, name, email, category, phone, source_csv, default_site, email1_link, billing_link, california_link, clinical_link, buyers_link`.
- Cấu hình SMTP / Gmail (đọc từ env, TUYỆT ĐỐI KHÔNG hardcode secret vào code hoặc log):
  - `/home/nguyen-son-minh/Downloads/MINHDANG/sellbird/.env` (`SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `GMAIL_*`)
  - `/home/nguyen-son-minh/Downloads/MINHDANG/sellbird/eglobaltelecare/.env` (`ANALYTICS_PASSWORD`, `TRACKER_URL`, `TRACKER_ADMIN_KEY`)
- Script Email 2 nền sẵn có: `/home/nguyen-son-minh/Downloads/MINHDANG/sellbird/scripts/rpm_email2_followup.py`

### 2. Server Tracking & API hành vi người đọc đã chạy sẵn trên VPS
Mỗi khi người nhận bấm link `?rid=...`, trang web tự gửi ngay hành động của họ về VPS (`https://eglobaltelecare.com/analytics/track.php`): `open_link`, `reading_section:<id>`, `click:<label>`, `download_pdf:<file>`, `submit_form:<id>`, `read_seconds`, `max_scroll`, `exit_section`, `ts_ca` (`America/Los_Angeles`).

Để kiểm tra xem một `rid` (hoặc tất cả người đọc từ Email 1) đang làm gì, gọi API:
- Tất cả người đọc từ Email 1:
  `GET https://eglobaltelecare.com/analytics/api.php?only_rid=1&days=30`
  Header: `X-Analytics-Key: <ANALYTICS_PASSWORD từ eglobaltelecare/.env>`
- Chi tiết dòng thời gian hành động của 1 người cụ thể:
  `GET https://eglobaltelecare.com/analytics/api.php?rid=<rid>`
  Header: `X-Analytics-Key: <ANALYTICS_PASSWORD>`
- Ngoài ra có Cloudflare KV API: `GET ${TRACKER_URL}/qualified` và `POST ${TRACKER_URL}/mark-sent` với `Authorization: Bearer ${TRACKER_ADMIN_KEY}`.

### 3. Yêu cầu triển khai chi tiết cho Sellbird

#### A. Lọc Lead & Gửi Email 1 (Gửi theo giờ hành chính California `America/Los_Angeles`)
1. Tạo script `/home/nguyen-son-minh/Downloads/MINHDANG/sellbird/scripts/rpm_email1_campaign.py` (kèm unit test pytest):
   - Đọc `/home/nguyen-son-minh/Downloads/MINHDANG/sellbird/data/rpm_email1_leads.json`.
   - Thêm bộ lọc `--filter-medical` để lọc ra đúng các phòng khám/bác sĩ Y tế phù hợp RPM (dựa vào `category`, loại bỏ các ngành không liên quan như piercing shop, dental không phù hợp nếu cần, và cho phép `--all` hoặc `--dry-run` để xem trước danh sách trước khi gửi).
   - Chọn đúng `email1_link` có chứa `?rid=<rid>` theo đối tượng:
     - Bác sĩ / Medical Clinic -> `clinical_link` (`https://clinical.eglobaltelecare.com/?rid=<rid>`) hoặc `california_link` (`https://california.eglobaltelecare.com/?rid=<rid>`)
     - Billing / Practice Manager -> `billing_link` (`https://billing.eglobaltelecare.com/?rid=<rid>`)
     - Owner / MSO / IPA -> `buyers_link` (`https://buyers.eglobaltelecare.com/?rid=<rid>`)
   - Nội dung Email 1 (ngắn gọn, tập trung vào **EGlobalTelcare** và thay đổi CMS CY2027 -21.1% CPT 99454/99445 tại California, chèn 1 link duy nhất `{email1_link}`, cuối mail có chữ ký rõ ràng & opt-out lịch sự).
   - Chống gửi trùng (idempotency): lưu trạng thái `email1_sent`, `email1_sent_at_ca`, `message_id`, `rid` vào SQLite `/home/nguyen-son-minh/Downloads/MINHDANG/sellbird/data/sellbird.db` (bảng `rpm_email_state`) hoặc JSON lock file để mỗi email chỉ nhận Email 1 tối đa 1 lần.
   - An toàn gửi SMTP: hỗ trợ `--dry-run` (mặc định), `--limit N` (ví dụ `--limit 10` khi test/warm-up), delay ngẫu nhiên 20–45s giữa mỗi mail, `Reply-To: minh23923@gmail.com`.
   - Khung giờ gửi chuẩn Mỹ: sử dụng `ZoneInfo("America/Los_Angeles")` — chỉ gửi Email 1 khi đang trong giờ làm việc California (`08:00–16:30 America/Los_Angeles`, Thứ 2–Thứ 6), có cờ `--ignore-window` để test tay khi cần.

#### B. Theo dõi hành vi & Gửi Email 2 tự động sáng hôm sau (08:30 AM California)
2. Nâng cấp `/home/nguyen-son-minh/Downloads/MINHDANG/sellbird/scripts/rpm_email2_followup.py` kết nối trực tiếp cả `https://eglobaltelecare.com/analytics/api.php?only_rid=1` (lấy `read_seconds >= 45` hoặc `sites_visited >= 2`, `last_action`, `top_section`, `date_ca`) lẫn `rpm_email_state` trong `sellbird.db`:
   - Nếu bác sĩ chỉ vừa bấm xem hôm nay theo lịch `America/Los_Angeles` (`date_ca >= today_ca`), GIỮ LẠI chưa gửi ngay — chỉ gửi vào sáng hôm sau trong khung `08:00–10:29 America/Los_Angeles`.
   - Nếu bác sĩ đã điền form trực tiếp trên web (`last_action` bắt đầu bằng `submit_form:`) hoặc đã được đánh dấu `email2_sent = true`, BỎ QUA không gửi trùng.
   - Nội dung Email 2 dùng ĐÚNG mẫu sau:
     ```text
     Chào Dr. {name},

     Tôi gửi bản PDF của tài liệu về {topic} mà bác sĩ đã xem hôm qua.
     Bản này có thể lưu lại để đội billing hoặc practice manager tham khảo.

     Tải PDF tại đây: {pdf_url}

     A resource by EGlobalTelcare
     ```
   - Trong đó `{pdf_url}` trỏ đúng file PDF của trang họ dừng đọc lâu nhất (`billing` -> `/rpm-billing-2027-guide.pdf`, `california` -> `/rpm-california-2027-guide.pdf`, `clinical` -> `/rpm-clinical-protocols-2027.pdf`, `buyers` -> `/rpm-buyers-scorecard-rfp-2027.pdf`).
   - Ghi trạng thái `email2_sent = 1` vào `sellbird.db` + gọi `/mark-sent` sau khi gửi thành công.

#### C. Ràng buộc tuân thủ bắt buộc
- Chỉ nhắc tới **EGlobalTelcare**, TUYỆT ĐỐI KHÔNG nhắc tên bất kỳ đối thủ RPM nào.
- KHÔNG hứa cam kết chắc chắn mức chi trả (`guaranteed reimbursement`), KHÔNG dùng cụm `HIPAA Certified`, `FDA-Cleared`, `ISO 13485`.
- KHÔNG gắn tracker hay gửi campaign vào `patient.eglobaltelecare.com`.

#### D. Kiểm thử trước khi bàn giao
1. Viết pytest cho: lọc lead, sinh link `?rid=`, idempotency chống gửi trùng, kiểm tra múi giờ PST/PDT `America/Los_Angeles`, và format Email 2.
2. Chạy `pytest` toàn bộ test mới + chạy thử `--dry-run --limit 5` trên dữ liệu thật `data/rpm_email1_leads.json` để xác nhận không có lỗi runtime.
```
