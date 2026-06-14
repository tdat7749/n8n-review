# Kênh nguồn: 520SG — tổng hợp series & tình trạng hoàn thành

Nguồn: https://www.youtube.com/@520SG
Loại nội dung: **沙雕动画 / 漫剧** (recap/nhại donghua hài hước). Phần lớn là **tập lẻ độc lập**
do studio **柒柒漫舍** sản xuất (nhân vật quen thuộc: 虾仁 "Hà Nhân"). Một số ít là **series nhiều
phần** — nhận biết qua chữ **「第X季」 (Phần/Mùa X)** hoặc tên tác phẩm trong ngoặc 【…】 ở tiêu đề.

## Cách kênh đánh dấu "đã hoàn / chưa hoàn"
- **Playlist 「完结」 (Hoàn kết)** = bộ sưu tập các truyện **ĐÃ HOÀN** — xem một mạch. Đây là danh
  sách "đã hoàn" chính.
- **6 playlist còn lại** = gom theo **thể loại** (đang cập nhật liên tục → coi như "chưa hoàn / nguồn mở").
- Tiêu đề có **「第二季」/「第三季」…** = series có phần tiếp theo (sequel).

## Playlists (số liệu thực, cập nhật 2026-06-14)

| # | Playlist (CN) | Nghĩa (VI) | Số video | Vai trò | Link |
|---|---|---|---:|---|---|
| 1 | 【完结的沙雕漫在这里呦】一口气看完 | **Truyện ĐÃ HOÀN** (xem một mạch) | **662** | ✅ Danh sách đã hoàn | https://www.youtube.com/playlist?list=PLK5y48y7YwkTruU6oLGAlHEgP1P61yajr |
| 2 | 【架空历史】 | Lịch sử giả tưởng (xuyên không sử) | 2026 | Thể loại (đang ra) | https://www.youtube.com/playlist?list=PLK5y48y7YwkTs3OnEQtJ-hydDmSb5HmZe |
| 3 | 【修仙玄幻】 | Tu tiên / huyền huyễn | 972 | Thể loại (đang ra) | https://www.youtube.com/playlist?list=PLK5y48y7YwkQoL37IlbxQyx1c-T5t0laL |
| 4 | 【都市奇遇】重生系统装逼打脸 | Đô thị kỳ ngộ (trùng sinh, hệ thống) | 810 | Thể loại (đang ra) | https://www.youtube.com/playlist?list=PLK5y48y7YwkQYdiOFicUPSZHBdJOhDLEx |
| 5 | 【末世灾变】 | Mạt thế / tận thế | 151 | Thể loại (đang ra) | https://www.youtube.com/playlist?list=PLK5y48y7YwkSa7rdBOdT4wMF4y9vKR2d2 |
| 6 | 【魂穿斗罗】 | Hồn xuyên Đấu La Đại Lục | 114 | Thể loại (đang ra) | https://www.youtube.com/playlist?list=PLK5y48y7YwkQcxFy6T5fdNGCMKiAhBbNU |
| 7 | 【热血搞笑】斗破 | Nhiệt huyết hài hước (Đấu Phá) | 11 | Thể loại (đang ra) | https://www.youtube.com/playlist?list=PLK5y48y7YwkQEG2oV2f5W65DuP95IMOhK |

> Lưu ý: video có thể nằm trong nhiều playlist; tổng các playlist (≈4.7k) > số video trên trang
> /videos (≈4.3k). Trang /videos có TẤT CẢ, các playlist chỉ là cách gom nhóm.

## Dùng với pipeline
- Xử lý **một tập cụ thể**: thêm link video vào `scripts/videos.txt` (mỗi dòng 1 URL).
- Xử lý **cả một playlist/thể loại**: thêm **link playlist** vào `scripts/channels.txt`
  (yt-dlp duyệt được playlist). ⚠️ Các playlist thể loại RẤT lớn (hàng trăm–nghìn tập) → cân nhắc.
- Muốn ưu tiên **đồ đã hoàn**: dùng playlist #1 (662 tập) làm nguồn.
- Tình trạng đã dịch/đăng của từng video xem ở `output/upload_tracking.csv`
  (lệnh: `tracker.py export`).

## Tự cập nhật số liệu này
```bash
# số video mỗi playlist
docker compose -f docker-compose.yml -f docker-compose.gpu.yml exec n8n \
  yt-dlp --flat-playlist -I 1:1 --print '%(playlist_count)s | %(playlist_title)s' \
  'https://www.youtube.com/playlist?list=<PLAYLIST_ID>'
```
