#!/usr/bin/env python3
"""一条命令跑通：timeline.json -> mp4/封面/srt/发布包/resolved.json

用法:
  .venv/bin/python pipeline.py examples/sample.json --out ~/workspace/your_files/video-workflow-sample
  .venv/bin/python pipeline.py templates/history-zhouyu.json --out /tmp/out --dry-run

规格固定: 1080x1920 / 30fps CFR / libx264 CRF18 / faststart /
AAC 192k 48kHz 立体声 / loudnorm I=-16 TP=-1.5 LRA=11 / BGM 垫底淡出。
edge-tts 在本 VM 必须经本地 relay (127.0.0.1:18765)，本脚本自动拉起。
"""
import argparse, asyncio, json, math, os, re, socket, ssl, subprocess, sys, time
from pathlib import Path

HERE = Path(__file__).resolve().parent
RELAY = Path.home() / "workspace/papermorph-zhangben/tools/zhangben/ws_relay.py"
DEFAULT_BGM = Path.home() / "workspace/papermorph-wudai-liyu/liyu/books/liyu/music/bgm-src.mp3"
SANS = "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"
SERIF = "/usr/share/fonts/opentype/noto/NotoSerifCJK-Bold.ttc"
W, H, FPS = 1080, 1920, 30

PALETTES = {  # (top, bottom, accent, text, sub)
    "ink-red":     ((26, 18, 16), (58, 26, 22), (201, 162, 39), (245, 238, 220), (220, 190, 150)),
    "deep-blue":   ((10, 18, 38), (22, 42, 78), (201, 162, 39), (238, 242, 250), (170, 195, 230)),
    "dark-green":  ((12, 30, 24), (24, 58, 44), (201, 162, 39), (240, 245, 235), (175, 215, 190)),
    "warm-orange": ((44, 22, 10), (96, 44, 16), (255, 190, 80), (255, 246, 230), (255, 215, 170)),
    "chat-light":  ((240, 242, 245), (225, 230, 238), (7, 193, 96), (25, 28, 32), (110, 118, 128)),
}

def run(cmd, **kw):
    print("+", " ".join(str(c) for c in cmd)[:220], flush=True)
    subprocess.run([str(c) for c in cmd], check=True, **kw)

def probe_duration(p):
    out = subprocess.check_output(["ffprobe", "-v", "error", "-show_entries",
        "format=duration", "-of", "csv=p=0", str(p)], text=True)
    return float(out.strip())

# ---------- edge-tts + relay ----------
def ensure_relay():
    s = socket.socket()
    try:
        s.settimeout(1); s.connect(("127.0.0.1", 18765)); s.close(); return None
    except OSError:
        pass
    if not RELAY.exists():
        raise SystemExit(f"relay 脚本不存在: {RELAY}")
    proc = subprocess.Popen([sys.executable, str(RELAY)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(50):
        try:
            s = socket.socket(); s.settimeout(1); s.connect(("127.0.0.1", 18765)); s.close()
            print("relay 已拉起 127.0.0.1:18765"); return proc
        except OSError:
            time.sleep(0.2)
    raise SystemExit("relay 拉起失败")

async def synth(text, voice, path):
    """返回 (audio_path, word_boundaries[(offset_s, dur_s, text)])"""
    import edge_tts, edge_tts.communicate as comm_mod, edge_tts.network as net_mod
    ctx = ssl.create_default_context(cafile="/etc/ssl/certs/ca-certificates.crt")
    net_mod.SSL_CTX = ctx; comm_mod.SSL_CTX = ctx
    if "127.0.0.1" not in comm_mod.WSS_URL:
        comm_mod.WSS_URL = comm_mod.WSS_URL.replace(
            "wss://speech.platform.bing.com", "ws://127.0.0.1:18765")
    for attempt in range(5):
        bounds, data = [], bytearray()
        try:
            c = edge_tts.Communicate(text, voice["name"],
                                     rate=voice.get("rate", "+0%"),
                                     pitch=voice.get("pitch", "+0Hz"))
            async for chunk in c.stream():
                if chunk["type"] == "audio":
                    data += chunk["data"]
                elif chunk["type"] in ("WordBoundary", "SentenceBoundary"):
                    bounds.append((chunk["offset"] / 1e7, chunk["duration"] / 1e7, chunk["text"]))
            if len(data) > 1000:
                path.write_bytes(bytes(data)); return bounds
        except Exception as e:
            print(f"tts retry {attempt}: {e}", file=sys.stderr); await asyncio.sleep(2 * (attempt + 1))
    raise RuntimeError(f"配音失败: {text[:30]}")

# ---------- 字幕切分 ----------
def split_sentences(text):
    parts = re.split(r"(?<=[。！？；])", text)
    return [p.strip() for p in parts if p.strip()]

def chunks(text, limit=26):
    out = []
    for s in split_sentences(text):
        while len(s) > limit:
            cut = max(s.rfind("，", 0, limit), s.rfind("、", 0, limit))
            if cut < 6: cut = limit - 1
            out.append(s[:cut + 1]); s = s[cut + 1:]
        if s: out.append(s)
    return out

def sentence_times(text, bounds, dur):
    """句级起止：优先 WordBoundary 累计对齐，否则按字数比例。"""
    sents = split_sentences(text)
    if bounds and len(sents) > 1:
        # 在 boundary 序列里按累计字数推进到每句末尾，取该词结束时刻
        times, target, acc, idx = [], 0, 0, 0
        for s in sents:
            target += len(re.sub(r"\W", "", s))
            while idx < len(bounds) and acc < target:
                acc += len(re.sub(r"\W", "", bounds[idx][2])); idx += 1
            j = max(idx - 1, 0)
            times.append(bounds[j][0] + bounds[j][1])
        times[-1] = dur
        starts = [0.0] + times[:-1]
        out = []
        for s, a, b in zip(sents, starts, times):
            out.append((s, round(a, 3), round(min(max(b, a + 0.2), dur), 3)))
        return out, "word-boundary"
    total = sum(len(s) for s in sents) or 1
    out, t = [], 0.0
    for s in sents:
        d = dur * len(s) / total
        out.append((s, round(t, 3), round(t + d, 3))); t += d
    return out, "proportional"

def ts_srt(t):
    ms = int(round(t * 1000)); h, ms = divmod(ms, 3600000); m, ms = divmod(ms, 60000); s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"

def ts_ass(t):
    cs = int(round(t * 100)); h, cs = divmod(cs, 360000); m, cs = divmod(cs, 6000); s, cs = divmod(cs, 100)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"

def wrap14(s):
    return s if len(s) <= 14 else s[:14] + "\\N" + s[14:]

# ---------- PIL 画面 ----------
from PIL import Image, ImageDraw, ImageFont

def font(path, size): return ImageFont.truetype(path, size)

def gradient(pal):
    top, bot = pal[0], pal[1]
    img = Image.new("RGB", (W, H))
    d = ImageDraw.Draw(img)
    for y in range(H):
        f = y / H
        d.line([(0, y), (W, y)], fill=tuple(int(top[i] + (bot[i] - top[i]) * f) for i in range(3)))
    return img

def fit(draw, text, path, max_w, start):
    size = start
    while size > 30:
        f = font(path, size)
        if draw.textlength(text, font=f) <= max_w: return f
        size -= 8
    return font(path, 30)

def center(draw, text, y, f, fill, stroke=0):
    w = draw.textlength(text, font=f)
    draw.text(((W - w) / 2, y), text, font=f, fill=fill,
              stroke_width=stroke, stroke_fill=(0, 0, 0) if stroke else None)
    return y + f.size

def scenery(d, pal):
    accent = pal[2]
    d.ellipse([W - 330, 150, W - 150, 330], fill=(238, 230, 205))          # 月
    d.polygon([(0, 1500), (300, 1150), (620, 1500)], fill=(0, 0, 0))       # 山影
    d.polygon([(420, 1500), (780, 1080), (1080, 1500)], fill=(10, 10, 12))
    d.rectangle([0, 1480, W, H], fill=(8, 8, 10))
    d.line([(80, 420), (80, 1480)], fill=accent, width=3)                  # 旗杆
    d.polygon([(80, 420), (300, 470), (80, 540)], fill=(165, 32, 28))      # 旗

def draw_bigcard(visual, label, pal_name):
    pal = PALETTES.get(pal_name, PALETTES["ink-red"])
    img = gradient(pal); d = ImageDraw.Draw(img)
    if pal_name != "chat-light": scenery(d, pal)
    if label:
        d.rectangle([0, 0, W, 110], fill=(0, 0, 0))
        center(d, label, 22, font(SANS, 52), pal[2])
    y = 560
    for line in str(visual.get("headline", "")).split("\n"):
        y = center(d, line, y, fit(d, line, SERIF, W - 140, 190), pal[3], stroke=2) + 30
    if visual.get("sub"):
        y = center(d, visual["sub"], y + 10, fit(d, visual["sub"], SANS, W - 180, 72), pal[2]) + 60
    for ln in visual.get("lines", []):
        y = center(d, ln, y, fit(d, ln, SANS, W - 200, 60), pal[4]) + 34
    if visual.get("seal"):
        d.rounded_rectangle([W - 230, H - 330, W - 90, H - 190], 14, fill=(165, 32, 28))
        center_x = W - 160
        f = font(SERIF, 84); tw = d.textlength(visual["seal"], font=f)
        d.text((center_x - tw / 2, H - 315), visual["seal"], font=f, fill=(250, 240, 220))
    return img

def draw_chat(visual, label, pal_name):
    pal = PALETTES["chat-light"]
    img = gradient(pal); d = ImageDraw.Draw(img)
    d.rectangle([0, 0, W, 130], fill=(247, 247, 247))
    center(d, "聊天", 34, font(SANS, 56), (25, 28, 32))
    y = 220
    for b in visual.get("bubbles", []):
        text = b["text"]; f = font(SANS, 54)
        # 按 13 字折行
        lines = [text[i:i + 13] for i in range(0, len(text), 13)] or [""]
        bw = max(d.textlength(l, font=f) for l in lines) + 64
        bh = len(lines) * 72 + 44
        if b.get("from") == "user":
            x1 = W - 60 - bw; fill = (149, 236, 105)
            d.ellipse([W - 150, y, W - 60, y + 90], fill=(90, 140, 200))
            x1 -= 110
        else:
            x1 = 170; fill = (255, 255, 255)
            d.ellipse([60, y, 150, y + 90], fill=(60, 60, 70))
        d.rounded_rectangle([x1, y, x1 + bw, y + bh], 22, fill=fill)
        for i, l in enumerate(lines):
            d.text((x1 + 32, y + 22 + i * 72), l, font=f, fill=(20, 22, 26))
        y += bh + 56
    return img

def draw_product(visual, label, pal_name):
    img = draw_bigcard(visual, label, pal_name)
    if visual.get("price"):
        d = ImageDraw.Draw(img)
        d.ellipse([W // 2 - 240, 1180, W // 2 + 240, 1500], fill=(201, 32, 28))
        f = fit(d, visual["price"], SANS, 400, 170)
        tw = d.textlength(visual["price"], font=f)
        d.text(((W - tw) / 2, 1252), visual["price"], font=f, fill=(255, 240, 210))
    return img

def draw_scene(scene):
    v = scene["visual"]; pal = v.get("palette", "ink-red")
    t = v.get("type", "bigcard")
    if t == "chat": return draw_chat(v, scene.get("label", ""), pal)
    if t == "product": return draw_product(v, scene.get("label", ""), pal)
    return draw_bigcard(v, scene.get("label", ""), pal)

def draw_cover(cover):
    pal = PALETTES.get(cover.get("palette", "ink-red"), PALETTES["ink-red"])
    img = gradient(pal); d = ImageDraw.Draw(img)
    if cover.get("palette") != "chat-light": scenery(d, pal)
    lines = cover["lines"]; y = 520 if len(lines) > 1 else 680
    for line in lines:
        y = center(d, line, y, fit(d, line, SERIF, W - 120, 240), pal[3], stroke=3) + 44
    if cover.get("sub"):
        center(d, cover["sub"], y + 30, fit(d, cover["sub"], SANS, W - 180, 64), pal[2])
    return img

# ---------- 主流程 ----------
async def build(tl, outdir, workdir):
    slug = tl["slug"]; voice = tl["voice"]
    relay = ensure_relay()
    scenes_meta, seg_files, cues = [], [], []
    cursor = 0.0
    try:
        for i, scene in enumerate(tl["scenes"]):
            narration = (scene.get("narration") or "").strip()
            pad = float(scene.get("pad_after", 0.45))
            if narration:
                mp3 = workdir / f"voice{i}.mp3"
                bounds = await synth(narration, voice, mp3)
                adur = probe_duration(mp3)
                sents, align = sentence_times(scene.get("subtitle") or narration, bounds, adur)
            else:
                mp3, adur, sents, align = None, float(scene.get("duration", 3.0)), [], "silent"
            seg_dur = adur + pad
            img_path = workdir / f"scene{i}.jpg"
            draw_scene(scene).save(img_path, quality=92)
            seg = workdir / f"seg{i}.mp4"
            trans = scene.get("transition", "fade")
            vf = (f"scale=1200:2133,zoompan=z='min(1+0.0006*on,1.07)':d={int(seg_dur*FPS)+1}"
                  f":s={W}x{H}:fps={FPS}")
            if trans in ("fade", "dip"):
                vf += f",fade=t=in:st=0:d=0.3,fade=t=out:st={max(seg_dur-0.3,0):.2f}:d=0.3"
            vf += ",scale=in_range=full:out_range=limited,format=yuv420p"  # JPEG 全范围 -> yuv420p
            cmd = ["ffmpeg", "-y", "-v", "error", "-loop", "1", "-i", img_path]
            if mp3: cmd += ["-i", mp3]
            else: cmd += ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
            cmd += ["-vf", vf, "-af", f"aresample=48000,apad,atrim=0:{seg_dur:.3f}",
                    "-t", f"{seg_dur:.3f}", "-r", FPS, "-fps_mode", "cfr",
                    "-c:v", "libx264", "-preset", "medium", "-crf", "18",
                    "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k",
                    "-ar", "48000", "-ac", "2", seg]
            run(cmd)
            seg_files.append(seg)
            for text, a, b in sents:
                # 句内再切 ≤26 字，按字数比例分时
                parts = chunks(text); tot = sum(len(p) for p in parts) or 1; t = a
                for p in parts:
                    d = (b - a) * len(p) / tot
                    cues.append((cursor + t, cursor + t + d, p)); t += d
            scenes_meta.append({"id": scene["id"], "start": round(cursor, 3),
                                "end": round(cursor + seg_dur, 3),
                                "audio_duration": round(adur, 3), "align": align,
                                "sentences": [{"text": s, "start": round(cursor + a, 3),
                                               "end": round(cursor + b, 3)} for s, a, b in sents]})
            cursor += seg_dur
            print(f"scene {scene['id']}: {seg_dur:.2f}s align={align}")
    finally:
        if relay: relay.terminate()

    total = cursor
    listfile = workdir / "list.txt"
    listfile.write_text("".join(f"file '{s}'\n" for s in seg_files))
    raw = workdir / "raw.mp4"
    run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", listfile,
         "-c", "copy", raw])

    # 字幕 ASS + SRT
    ass = workdir / "subs.ass"
    head = ("[Script Info]\nScriptType: v4.00+\nPlayResX: 1080\nPlayResY: 1920\n\n"
            "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, OutlineColour, "
            "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV\n"
            "Style: Default,Noto Sans CJK SC,58,&H00FFFFFF,&H00000000,1,4,0,2,60,60,150\n\n"
            "[Events]\nFormat: Layer, Start, End, Style, Text\n")
    ass.write_text(head + "".join(
        f"Dialogue: 0,{ts_ass(a)},{ts_ass(b)},Default,{wrap14(t)}\n" for a, b, t in cues),
        encoding="utf-8")
    srt_path = outdir / f"{slug}.srt"
    srt_path.write_text("\n".join(
        f"{i+1}\n{ts_srt(a)} --> {ts_srt(b)}\n{t}\n" for i, (a, b, t) in enumerate(cues)),
        encoding="utf-8")

    # 最终合成: 烧字幕 + BGM 垫底 + loudnorm
    bgm = tl.get("bgm") or {}
    bgm_path = bgm.get("path", str(DEFAULT_BGM))
    if bgm_path: bgm_path = os.path.expanduser(bgm_path)
    vol = float(bgm.get("volume", 0.12))
    out_mp4 = outdir / f"{slug}.mp4"
    loud = "loudnorm=I=-16:TP=-1.5:LRA=11"
    if bgm_path and Path(bgm_path).exists() and vol > 0:
        fc = (f"[0:v]ass={ass}[v];"
              f"[1:a]atrim=0:{total:.3f},volume={vol},afade=t=out:st={max(total-3,0):.2f}:d=3[bg];"
              f"[0:a][bg]amix=inputs=2:duration=first:dropout_transition=0,{loud}[a]")
        cmd = ["ffmpeg", "-y", "-v", "error", "-i", raw, "-stream_loop", "-1", "-i", bgm_path,
               "-filter_complex", fc, "-map", "[v]", "-map", "[a]"]
    else:
        if bgm_path and vol > 0: print(f"WARN BGM 不存在，跳过: {bgm_path}", file=sys.stderr)
        cmd = ["ffmpeg", "-y", "-v", "error", "-i", raw,
               "-vf", f"ass={ass}", "-af", loud]
    cmd += ["-r", FPS, "-fps_mode", "cfr", "-c:v", "libx264", "-preset", "medium",
            "-crf", "18", "-maxrate", "10M", "-bufsize", "20M", "-profile:v", "high",
            "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
            "-ac", "2", "-movflags", "+faststart", out_mp4]
    run(cmd)

    cover_path = outdir / f"{slug}-cover.jpg"
    draw_cover(tl["cover"]).save(cover_path, quality=92)

    resolved = {"slug": slug, "line": tl["line"], "total_duration": round(total, 3),
                "voice": voice, "scenes": scenes_meta}
    (outdir / f"{slug}.resolved.json").write_text(
        json.dumps(resolved, ensure_ascii=False, indent=1), encoding="utf-8")

    pub = tl["publish"]
    pack = outdir / f"{slug}-publish-pack.md"
    titles = "\n".join(f"{i+1}. {t}" for i, t in enumerate(pub["titles"][:3]))
    tags = " ".join(pub["tags"][:4])
    pack.write_text(f"""# 发布包：{tl['title']}

- 成片：`{slug}.mp4`（{total:.1f}s，1080×1920/30fps/CRF18/AAC192k/loudnorm-16）
- 封面：`{slug}-cover.jpg`　字幕：`{slug}.srt`
- 声音：{voice['name']} {voice.get('rate','')}（{voice.get('note','')}）

## 标题三选一
{titles}

## 简介
{pub['intro']}

## 标签（≤4）
{tags}

## 置顶评论
{pub['pinned']}

## 备注
{pub.get('notes','')}
""", encoding="utf-8")
    print(f"DONE {out_mp4} {total:.1f}s")
    return out_mp4

def validate(tl):
    assert tl.get("slug") and tl.get("line") in ("history", "chat", "merchant"), "slug/line 必填"
    assert tl.get("scenes"), "scenes 不能为空"
    assert len(tl["publish"]["titles"]) >= 3, "标题要三选一"
    assert len(tl["publish"]["tags"]) <= 4, "标签 ≤4"
    for s in tl["scenes"]:
        assert s.get("id") and s.get("visual", {}).get("type") in ("bigcard", "chat", "product"), s
        if not (s.get("narration") or "").strip():
            assert s.get("duration"), f"无声场景 {s['id']} 须给 duration"

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("timeline")
    ap.add_argument("--out", required=True)
    ap.add_argument("--work", default=None, help="中间文件目录，缺省 <out>/.work-<slug>")
    ap.add_argument("--dry-run", action="store_true", help="只校验 JSON 并打印场景表")
    a = ap.parse_args()
    tl = json.loads(Path(a.timeline).read_text(encoding="utf-8"))
    validate(tl)
    if a.dry_run:
        for s in tl["scenes"]:
            print(s["id"], len(s.get("narration") or ""), "字", s["visual"]["type"])
        print("dry-run OK"); return
    outdir = Path(os.path.expanduser(a.out)); outdir.mkdir(parents=True, exist_ok=True)
    workdir = Path(a.work) if a.work else outdir / f".work-{tl['slug']}"
    workdir.mkdir(parents=True, exist_ok=True)
    asyncio.run(build(tl, outdir, workdir))

if __name__ == "__main__":
    main()
