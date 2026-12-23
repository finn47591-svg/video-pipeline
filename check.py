#!/usr/bin/env python3
"""成片校验（借 FFmpeg Skill 的 probe→verify 思路自写，不依赖其代码）。

查: 时长/分辨率/fps(CFR)/视频码率/音频码率采样率声道/响度(loudnorm JSON 实测)/
真峰值/全解码无错/黑帧占比/静音段。缺失字段按失败处理，不当 0。
用法: python3 check.py 成片.mp4 [--expect-duration 60-90] [--json]
退出码 0=全过, 1=有 FAIL。
"""
import argparse, json, re, subprocess, sys

SPEC = dict(w=1080, h=1920, fps=30, a_br_min=150_000, a_sr=48000, channels=2,
            lufs=(-17.5, -14.5), tp_max=-1.0)

def probe(path):
    out = subprocess.check_output(["ffprobe", "-v", "error", "-show_streams",
        "-show_format", "-of", "json", path], text=True)
    return json.loads(out)

def loudness(path):
    p = subprocess.run(["ffmpeg", "-i", path, "-vn", "-af",
        "loudnorm=I=-16:TP=-1.5:LRA=11:print_format=json", "-f", "null", "-"],
        capture_output=True, text=True)
    m = re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", p.stderr, re.S)
    if not m: return None
    d = json.loads(m.group(0))
    return {"i": float(d["input_i"]), "tp": float(d["input_tp"]), "lra": float(d["input_lra"])}

def full_decode(path):
    p = subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-f", "null", "-"],
                       capture_output=True, text=True)
    return p.returncode == 0 and not p.stderr.strip(), p.stderr.strip()[:300]

def black_silence(path, dur):
    p = subprocess.run(["ffmpeg", "-i", path, "-vf", "blackdetect=d=1.0:pix_th=0.10",
        "-af", "silencedetect=noise=-50dB:d=2.0", "-f", "null", "-"],
        capture_output=True, text=True)
    blacks = re.findall(r"black_start:([\d.]+) black_end:([\d.]+)", p.stderr)
    black_s = sum(float(b) - float(a) for a, b in blacks)
    sils = re.findall(r"silence_start: ([\d.]+)", p.stderr)
    return round(black_s, 2), len(sils)

def main():
    ap = argparse.ArgumentParser(); ap.add_argument("file")
    ap.add_argument("--expect-duration", default=None, help="如 60-90")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    rows = []
    def row(name, ok, detail): rows.append({"check": name, "pass": bool(ok), "detail": detail})

    pr = probe(a.file)
    v = next((s for s in pr["streams"] if s["codec_type"] == "video"), None)
    au = next((s for s in pr["streams"] if s["codec_type"] == "audio"), None)
    dur = float(pr["format"].get("duration") or 0)
    row("duration", dur > 0, f"{dur:.2f}s")
    if a.expect_duration:
        lo, hi = (float(x) for x in a.expect_duration.split("-"))
        row("duration_range", lo <= dur <= hi, f"{dur:.1f}s in [{lo},{hi}]")
    if v:
        row("resolution", (v["width"], v["height"]) == (SPEC["w"], SPEC["h"]),
            f"{v['width']}x{v['height']}")
        num, den = (int(x) for x in v["avg_frame_rate"].split("/"))
        fps = num / den if den else 0
        rnum, rden = (int(x) for x in v["r_frame_rate"].split("/"))
        row("fps_cfr", abs(fps - SPEC["fps"]) < 0.01 and abs(rnum / rden - fps) < 0.01,
            f"avg={fps:.3f} r={rnum/rden:.3f}")
        vbr = int(v.get("bit_rate") or 0)
        row("video_bitrate", vbr > 0, f"{vbr/1e6:.2f} Mbps ({v['codec_name']})")
        row("pix_fmt", v.get("pix_fmt") == "yuv420p", str(v.get("pix_fmt")))
    else:
        row("video_stream", False, "无视频流")
    if au:
        abr = int(au.get("bit_rate") or 0)
        row("audio", au["codec_name"] == "aac" and abr >= SPEC["a_br_min"]
            and int(au["sample_rate"]) == SPEC["a_sr"] and au["channels"] == SPEC["channels"],
            f"{au['codec_name']} {abr//1000}kbps {au['sample_rate']}Hz {au['channels']}ch")
    else:
        row("audio_stream", False, "无音频流")
    loud = loudness(a.file)
    if loud:
        row("loudness_lufs", SPEC["lufs"][0] <= loud["i"] <= SPEC["lufs"][1],
            f"I={loud['i']:.1f} LUFS (目标 -16)")
        row("true_peak", loud["tp"] <= SPEC["tp_max"], f"TP={loud['tp']:.1f} dBTP")
    else:
        row("loudness_lufs", False, "loudnorm 测量失败")
    ok, err = full_decode(a.file)
    row("full_decode", ok, err or "全片解码无错误")
    black_s, n_sil = black_silence(a.file, dur)
    row("black_frames", black_s <= max(1.0, dur * 0.05), f"黑场合计 {black_s}s")
    row("long_silence", n_sil == 0, f">2s 静音段 {n_sil} 处")

    passed = all(r["pass"] for r in rows)
    if a.json:
        print(json.dumps({"file": a.file, "pass": passed, "rows": rows}, ensure_ascii=False, indent=1))
    else:
        for r in rows:
            print(f"{'PASS' if r['pass'] else 'FAIL'}  {r['check']:<16} {r['detail']}")
        print("RESULT:", "ALL PASS" if passed else "HAS FAIL")
    sys.exit(0 if passed else 1)

if __name__ == "__main__":
    main()
