#!/usr/bin/env python3
"""translate_srt.py <zh.srt> <vi.srt> [title_out.txt]

Translate a Chinese SRT to natural spoken Vietnamese with Gemini, preserving
timestamps, and write a Vietnamese SRT (+ a Vietnamese title).

Built for the free tier's per-DAY request cap:
  * goes through gemini.py -> MULTIPLE keys, auto-rotated when one runs out;
  * sends FEW big batches (size from gemini.compute_batch_size());
  * CHECKPOINTS after every batch to vi_partial.json (next to vi.srt) and resumes
    from it, so a run that runs out of quota mid-video can continue later;
  * if ALL keys are exhausted, saves the checkpoint and EXITS 3 (no vi.srt yet),
    which process.py treats as a resumable pause rather than a failure.

Env: GEMINI_API_KEYS / GEMINI_API_KEY (see gemini.py), GEMINI_MODEL,
     TRANSLATE_BATCH (optional hard override of the computed batch size),
     TRANSLATE_RETRY_ROUNDS, TRANSLATE_RETRY_BATCH.
Prints the Vietnamese title on stdout.
"""
import json
import math
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gemini  # noqa: E402
from pipelog import log  # noqa: E402

QUOTA_EXIT = 3  # process.py maps this to a resumable pause (see process.py)

# Batch size: the token-budget algorithm in gemini.py, unless TRANSLATE_BATCH is
# explicitly set to override it.
_env_batch = os.environ.get("TRANSLATE_BATCH")
BATCH = int(_env_batch) if (_env_batch and int(_env_batch) > 0) else gemini.compute_batch_size()
RETRY_BATCH = int(os.environ.get("TRANSLATE_RETRY_BATCH", "100"))
RETRY_ROUNDS = int(os.environ.get("TRANSLATE_RETRY_ROUNDS", "2"))
SRT_TIME = re.compile(r"\d+:\d+:\d+[,.]\d+\s*-->\s*\d+:\d+:\d+[,.]\d+")

# The translation instructions. Edit them WITHOUT touching code in
# scripts/translate_prompt.txt (live-mounted); this embedded copy is the fallback
# used only if that file is missing/empty.
DEFAULT_RULES = (
    "Bạn là dịch giả chuyên nghiệp Trung->Việt cho kênh REVIEW/tóm tắt phim hoạt "
    "hình thể loại tu tiên, huyền huyễn, cổ trang (kiểu Đấu La Đại Lục, Phàm Nhân "
    "Tu Tiên...). Dưới đây là MỘT PHẦN phụ đề của video (mỗi đoạn có index), lấy "
    "từ nhận dạng giọng nói nên CÓ THỂ sai chính tả/ngắt câu.\n\n"
    "DỊCH sang tiếng Việt:\n"
    "1. Dịch THOÁT Ý, đúng nghĩa, tự nhiên như người Việt nói — KHÔNG word-by-word.\n"
    "2. Dùng ngữ cảnh để dịch NHẤT QUÁN: tên nhân vật, xưng hô (ta/ngươi/hắn/nàng/"
    "lão/sư phụ/sư huynh/tiền bối...) thống nhất trong cả video.\n"
    "3. GIỮ thuật ngữ thể loại bằng Hán-Việt quen thuộc: 武魂=võ hồn, 魂师=hồn sư, "
    "魂环=hồn hoàn, 魂力=hồn lực, 魂兽=hồn thú, 宗门=tông môn, 修为=tu vi, 灵根=linh "
    "căn, 元神=nguyên thần, 突破=đột phá, 境界=cảnh giới, 长老=trưởng lão, 废物=phế vật.\n"
    "4. Văn phong thuyết minh review: gọn, có nhịp, dễ nghe khi lồng tiếng. Bỏ từ "
    "đệm vô nghĩa/lặp do nhận dạng sai.\n"
    "5. Đoạn cụt/sai do ASR thì suy luận theo ngữ cảnh cho mượt.\n"
    "6. TUYỆT ĐỐI dịch HẾT mọi index sang tiếng Việt — KHÔNG để sót, KHÔNG giữ "
    "nguyên tiếng Trung. Mỗi index đúng MỘT câu tiếng Việt.\n"
    "7. NGẮN GỌN để lồng tiếng kịp: mỗi câu tiếng Việt có số chữ TƯƠNG ĐƯƠNG (không "
    "dài hơn) lời gốc, đủ ý là dừng — KHÔNG thêm chữ thừa/giải thích. Câu quá dài sẽ "
    "bị đọc nhanh, nghe không kịp.\n"
)


def _load_rules():
    """Load the editable prompt file if present; else use the embedded default."""
    path = os.environ.get("TRANSLATE_PROMPT_FILE",
                          os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                       "translate_prompt.txt"))
    try:
        with open(path, encoding="utf-8") as f:
            txt = f.read().strip()
        if txt:
            log(f"using prompt from {path}")
            return txt + "\n"
    except OSError:
        pass
    return DEFAULT_RULES


RULES = _load_rules()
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


# --- checkpoint (resume across quota exhaustion / interruption) ------------
def _ckpt_path(vi_path):
    return os.path.join(os.path.dirname(os.path.abspath(vi_path)), "vi_partial.json")


def load_checkpoint(vi_path):
    try:
        with open(_ckpt_path(vi_path), encoding="utf-8") as f:
            d = json.load(f)
        return d.get("title", ""), {int(k): v for k, v in d.get("items", {}).items()}
    except (OSError, ValueError):
        return "", {}


def save_checkpoint(vi_path, title, vi_map):
    p = _ckpt_path(vi_path)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"title": title, "items": {str(k): v for k, v in vi_map.items()}},
                  f, ensure_ascii=False)
    os.replace(tmp, p)


def _translate_batch(batch, want_title):
    prompt = (RULES + (TITLE_RULE if want_title else "Để title = \"\".\n")
              + "\nChỉ trả JSON đúng schema. Các đoạn:\n"
              + json.dumps([{"index": s["index"], "zh": s["zh"]} for s in batch],
                           ensure_ascii=False))
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.3,
            "maxOutputTokens": gemini.MAX_OUTPUT_TOKENS,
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
    # Thinking tokens count against maxOutputTokens and can starve/truncate the
    # JSON on big batches — disable on 2.5 models (no effect on the translation).
    if "2.5" in gemini.MODEL:
        payload["generationConfig"]["thinkingConfig"] = {"thinkingBudget": 0}

    resp = gemini.call(payload, tag=f"translate {len(batch)} seg")
    # Defensive: a truncated/blocked response (finishReason=MAX_TOKENS, safety
    # block, ...) gives missing fields / invalid JSON. Don't crash — return what
    # parsed; unfilled segments are recovered by the retry pass in small chunks.
    try:
        text = resp["candidates"][0]["content"]["parts"][0]["text"]
        obj = json.loads(text)
    except (KeyError, IndexError, ValueError) as e:
        finish = (resp.get("candidates") or [{}])[0].get("finishReason", "?")
        log(f"[warn] unparseable batch ({len(batch)} segs, finish={finish}): {e}; "
            "recovering in smaller chunks")
        return "", {}
    return obj.get("title", "").strip(), {int(o["index"]): o["vi"]
                                          for o in obj.get("items", []) if "index" in o}


def gemini_translate(segments, vi_path):
    title, vi_map = load_checkpoint(vi_path)
    todo = [s for s in segments if not vi_map.get(s["index"], "").strip()]
    cached = len(segments) - len(todo)
    n_req = math.ceil(len(todo) / BATCH) if todo else 0
    log(f"[plan] {len(segments)} segs ({cached} cached, {len(todo)} to do) @ batch "
        f"{BATCH} -> ~{n_req} request(s); budget left today ~{gemini.budget_remaining()}")
    if not todo:
        return title, vi_map

    try:
        # Main pass — few big batches over the not-yet-done segments.
        for i in range(0, len(todo), BATCH):
            chunk = todo[i:i + BATCH]
            want_title = not title
            t, m = _translate_batch(chunk, want_title=want_title)
            if want_title and t:
                title = t
            vi_map.update(m)
            save_checkpoint(vi_path, title, vi_map)           # checkpoint each batch

        # Second-chance passes for any dropped/blank index, in small chunks.
        for _ in range(RETRY_ROUNDS):
            missing = [s for s in segments if not vi_map.get(s["index"], "").strip()]
            if not missing:
                break
            log(f"re-translating {len(missing)} missing segment(s)")
            for i in range(0, len(missing), RETRY_BATCH):
                _t, m = _translate_batch(missing[i:i + RETRY_BATCH], want_title=False)
                for idx, vi in m.items():       # fill blanks only; keep good ones
                    if vi.strip() and not vi_map.get(idx, "").strip():
                        vi_map[idx] = vi
                save_checkpoint(vi_path, title, vi_map)
    except gemini.QuotaExhausted as e:
        save_checkpoint(vi_path, title, vi_map)
        done = sum(1 for s in segments if vi_map.get(s["index"], "").strip())
        log(f"[quota] {e}")
        log(f"[quota] checkpoint saved: {done}/{len(segments)} segments translated. "
            "Re-run after the daily quota resets, or add more keys, to continue.")
        sys.exit(QUOTA_EXIT)
    return title, vi_map


def write_audit(zh_path, vi_path, segments, vi_map):
    """Record any segment still untranslated AFTER retries (with quota available)
    so a silent blank is never shipped unnoticed."""
    missing = [s for s in segments if not vi_map.get(s["index"], "").strip()]
    if not missing:
        return 0
    audit_path = os.path.join(
        os.path.dirname(os.path.abspath(vi_path)), "translate_audit.json")
    with open(audit_path, "w", encoding="utf-8") as f:
        json.dump({
            "zh_srt": zh_path, "vi_srt": vi_path,
            "total": len(segments), "missing": len(missing),
            "missing_segments": [
                {"index": s["index"], "time": s["time"], "zh": s["zh"]}
                for s in missing],
        }, f, ensure_ascii=False, indent=2)
    log(f"[ERROR][audit] {len(missing)}/{len(segments)} segment(s) untranslated "
        f"after {RETRY_ROUNDS} retries -> {audit_path}")
    return len(missing)


def main():
    if len(sys.argv) not in (3, 4):
        sys.exit("usage: translate_srt.py <zh.srt> <vi.srt> [title_out.txt]")
    zh_path, vi_path = sys.argv[1], sys.argv[2]
    title_out = sys.argv[3] if len(sys.argv) == 4 else None
    with open(zh_path, encoding="utf-8") as f:
        segments = parse_blocks(f.read())
    if not segments:
        sys.exit("no segments parsed from " + zh_path)

    title, vi_map = gemini_translate(segments, vi_path)   # may sys.exit(3) on quota

    # Reached only when translation completed (quota lasted): finalize outputs.
    write_audit(zh_path, vi_path, segments, vi_map)
    with open(vi_path, "w", encoding="utf-8") as f:
        for s in segments:
            # Never fall back to Chinese (edge-tts can't speak it); blank instead.
            vi = vi_map.get(s["index"], "").strip()
            f.write(f"{s['index']}\n{s['time']}\n{vi}\n\n")
    if title_out:
        with open(title_out, "w", encoding="utf-8") as f:
            f.write(title + "\n")
    try:                                  # checkpoint no longer needed once done
        os.remove(_ckpt_path(vi_path))
    except OSError:
        pass
    log(f"translated {len(segments)} segments -> {vi_path}")
    print(title)                          # stdout: Vietnamese title (for naming)


if __name__ == "__main__":
    main()
