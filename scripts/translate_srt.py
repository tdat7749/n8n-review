#!/usr/bin/env python3
"""translate_srt.py <zh.srt> <vi.srt>

CLI version of the n8n "Gemini Translate" step (handy for testing). Reads a
Chinese SRT, translates each segment to natural spoken Vietnamese via Gemini
2.5 Flash (preserving timestamps), and writes a Vietnamese SRT.

Env: GEMINI_API_KEY  (and optional GEMINI_MODEL, default gemini-2.5-flash)
Prints the output path.
"""
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")
# Translate in batches so big videos don't truncate the response (which would
# leave segments untranslated -> Chinese leaks into the output).
BATCH = int(os.environ.get("TRANSLATE_BATCH", "100"))
SRT_TIME = re.compile(r"\d+:\d+:\d+[,.]\d+\s*-->\s*\d+:\d+:\d+[,.]\d+")

RULES = (
    "Bạn là dịch giả chuyên nghiệp Trung->Việt cho kênh REVIEW/tóm tắt phim hoạt "
    "hình thể loại tu tiên, huyền huyễn, cổ trang (kiểu Đấu La Đại Lục, Phàm Nhân "
    "Tu Tiên...). Dưới đây là MỘT PHẦN phụ đề của video (mỗi đoạn có index), lấy "
    "từ nhận dạng giọng nói nên CÓ THỂ sai chính tả/ngắt câu.\n\n"
    "DỊCH sang tiếng Việt:\n"
    "1. Dịch THOÁT Ý, đúng nghĩa, tự nhiên như người Việt nói — KHÔNG word-by-word.\n"
    "2. Dùng ngữ cảnh để dịch NHẤT QUÁN: tên nhân vật, xưng hô (ta/ngươi/hắn/nàng/"
    "lão/sư phụ/sư huynh/tiền bối...) thống nhất.\n"
    "3. GIỮ thuật ngữ thể loại bằng Hán-Việt quen thuộc: 武魂=võ hồn, 魂师=hồn sư, "
    "魂环=hồn hoàn, 魂力=hồn lực, 魂兽=hồn thú, 宗门=tông môn, 修为=tu vi, 灵根=linh "
    "căn, 元神=nguyên thần, 突破=đột phá, 境界=cảnh giới, 长老=trưởng lão, 废物=phế vật.\n"
    "4. Văn phong thuyết minh review: gọn, có nhịp, dễ nghe khi lồng tiếng. Bỏ từ "
    "đệm vô nghĩa/lặp do nhận dạng sai.\n"
    "5. Đoạn cụt/sai do ASR thì suy luận theo ngữ cảnh cho mượt.\n"
    "6. TUYỆT ĐỐI dịch HẾT mọi index sang tiếng Việt — KHÔNG để sót, KHÔNG giữ "
    "nguyên tiếng Trung. Mỗi index đúng MỘT câu tiếng Việt.\n"
)
TITLE_RULE = (
    "TIÊU ĐỀ: đặt một tiêu đề tiếng Việt cho cả video, bám sát nội dung + đúng "
    "phong cách thể loại, hấp dẫn nhưng không sai lệch, không tự ý thay tên nhân "
    "vật bằng nhân vật game/anime khác. VIẾT HOA chữ đầu mỗi từ chính. Dưới 70 ký "
    "tự, KHÔNG emoji, KHÔNG ký tự \\ / : * ? \" < > | .\n"
)


def parse_blocks(text):
    blocks = []
    for b in re.split(r"\n\s*\n", text.strip()):
        lines = b.splitlines()
        if len(lines) < 2:
            continue
        try:
            idx = int(lines[0])
        except ValueError:
            continue
        time_line = next((l for l in lines if SRT_TIME.search(l)), None)
        if not time_line:
            continue
        body = " ".join(l for l in lines[2:] if l.strip()).strip()
        blocks.append({"index": idx, "time": time_line, "zh": body})
    return blocks


def _request(url, payload):
    data = json.dumps(payload).encode()
    last = None
    for attempt in range(1, 6):
        try:
            req = urllib.request.Request(
                url, data=data, headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")
            if e.code in (429, 500, 503) and attempt < 5:
                last = f"{e.code}"; time.sleep(min(5 * attempt, 30)); continue
            sys.exit(f"Gemini failed [{e.code}]: {body}")
        except urllib.error.URLError as e:
            last = str(e); time.sleep(min(5 * attempt, 30))
    sys.exit(f"Gemini failed after retries: {last}")


def _translate_batch(url, batch, want_title):
    prompt = (RULES + (TITLE_RULE if want_title else "Để title = \"\".\n")
              + "\nChỉ trả JSON đúng schema. Các đoạn:\n"
              + json.dumps([{"index": s["index"], "zh": s["zh"]} for s in batch],
                           ensure_ascii=False))
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.3,
            "maxOutputTokens": 16384,
            "responseMimeType": "application/json",
            "responseSchema": {
                "type": "OBJECT",
                "properties": {
                    "title": {"type": "STRING"},
                    "items": {
                        "type": "ARRAY",
                        "items": {
                            "type": "OBJECT",
                            "properties": {
                                "index": {"type": "INTEGER"},
                                "vi": {"type": "STRING"},
                            },
                            "required": ["index", "vi"],
                        },
                    },
                },
                "required": ["items"],
            },
        },
    }
    resp = _request(url, payload)
    obj = json.loads(resp["candidates"][0]["content"]["parts"][0]["text"])
    return obj.get("title", "").strip(), {int(o["index"]): o["vi"] for o in obj.get("items", [])}


def gemini_translate(segments):
    key = os.environ.get("GEMINI_API_KEY")
    if not key:
        sys.exit("GEMINI_API_KEY is not set")
    url = (f"https://generativelanguage.googleapis.com/v1beta/models/"
           f"{MODEL}:generateContent?key={key}")
    title, vi_map = "", {}
    for i in range(0, len(segments), BATCH):
        t, m = _translate_batch(url, segments[i:i + BATCH], want_title=(i == 0))
        if i == 0 and t:
            title = t
        vi_map.update(m)
    return title, vi_map


def main():
    if len(sys.argv) not in (3, 4):
        sys.exit("usage: translate_srt.py <zh.srt> <vi.srt> [title_out.txt]")
    zh_path, vi_path = sys.argv[1], sys.argv[2]
    title_out = sys.argv[3] if len(sys.argv) == 4 else None
    with open(zh_path, encoding="utf-8") as f:
        segments = parse_blocks(f.read())
    if not segments:
        sys.exit("no segments parsed from " + zh_path)

    title, vi_map = gemini_translate(segments)

    missing = sum(1 for s in segments if s["index"] not in vi_map)
    if missing:
        print(f"[warn] {missing}/{len(segments)} segments missing translation",
              file=sys.stderr)
    with open(vi_path, "w", encoding="utf-8") as f:
        for s in segments:
            # Never fall back to Chinese (edge-tts can't speak it); blank instead.
            vi = vi_map.get(s["index"], "").strip()
            f.write(f"{s['index']}\n{s['time']}\n{vi}\n\n")
    if title_out:
        with open(title_out, "w", encoding="utf-8") as f:
            f.write(title + "\n")
    # Print the Vietnamese title on stdout (used for file/upload naming).
    print(title)


if __name__ == "__main__":
    main()
