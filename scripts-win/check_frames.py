#!/usr/bin/env python
"""帧序列体检：静帧两两比对抓不到的六类画面问题。0 ERROR 才算过。

为什么要这一步（与 check_stills / check_motion 的分工）：
    check_stills  每场景只截 35% / 85% 两帧，比的是「动没动」；
    check_motion  比的是段尾与段中的动能量比值，抓「后半段站住了」。
    它们都抓不到这六类——
      1. 黑场   某一段整片纯黑：那一镜根本没渲出来，或素材路径断了；
      2. 呆帧   画面静止超过 1.2 秒：useCurrentFrame 没接到 style 上；
      3. 闪烁   单帧亮度突变、下一帧立刻复原：转场/特效漏了一帧；
      4. 空白   近乎纯色的帧：场景忘了放内容，但渐变底让「全黑」检查漏掉；
      5. 空画面 有渐变底、有极差、但没有结构（边密度低）——「空白」的补集；
      6. 压边   四边安全区里出现成片墨色：文字/元素压到画面边缘。

    其中「闪烁」按定义就抓不到：它只存在于一帧，35%/85% 两个采样点
    恰好踩中的概率微乎其微。所以这条命令吃的是**连续抽帧**，不是静帧。

用法（在片子工程目录下）：
    python scripts-win/check_frames.py .                      # 检 out/frames/，没有就 SKIP
    python scripts-win/check_frames.py . --dir out/frames --fps 30
    python scripts-win/check_frames.py . --video out/final-4k.mp4   # 有 ffmpeg 时直接吃成片

抽帧（两条路，任选其一）：
    A. 有 ffmpeg：ffmpeg -i out/final-4k.mp4 -vf scale=480:-2 -fps_mode passthrough out/frames/f%05d.png
       （也可以直接把 --video 交给本脚本，它自己跑这条命令）
    B. 没有 ffmpeg：stills.cmd . -Step 0.2 -Prefix x
       然后 python scripts-win/check_frames.py . --dir out/stills --pattern "x*.png" --step 0.2
       注意 B 路只能覆盖「闪烁/空白/空画面/压边」——黑场与呆帧的时长判定
       需要逐帧密度，稀疏采样下退化为按 --step 折算，精度自己掂量。

退出码：0 = 通过或有 WARN；1 = 有 ERROR；2 = 参数/环境错；3 = SKIP（没有帧可检）。
SKIP 用独立退出码，是为了让 verify 能把「没跑」和「跑过了」分开计数——
参考 check_offline 的既有语义，老项目没有 out/frames/ 不受影响。

判据设计参考 fourzkw/dsh-drawai 的 src/motion/qa.js（MIT），详见 docs/drawai借鉴记录.md。
"""

from __future__ import annotations

import argparse
import json
import math
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from PIL import Image

try:
    import numpy as np
except ImportError:  # pragma: no cover
    np = None

if sys.platform == "win32":
    for _s in (sys.stdout, sys.stderr):
        try:
            _s.reconfigure(encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass

EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}

# ---- 阈值（全部在 480 宽、灰度 0~255 的量纲下，与成片分辨率无关） ----
DEFAULTS = {
    "freeze_seconds": 1.2,   # 静止多久记一笔；>=2 倍升级为 ERROR
    "black_seconds": 0.3,    # 整段纯黑超过它记 ERROR（比呆帧更硬：黑=没内容）
    "black_mean": 12.0,      # 帧均亮度低于它算「黑」
    "black_max": 40.0,       # 且最亮像素也低于它，排除「暗场里有字幕」
    "flash_delta": 18.0,     # 单帧 Y 均值对前、后帧的跳变都要超过它
    "flash_restore": 8.0,    # 前后两帧差必须小于它，才算「复原」
    "empty_delta": 18.0,     # YMAX-YMIN 小于它 = 近乎纯色
    "empty_frames": 8,       # 连续多少帧空白记一段
    "edge_min": 0.1,         # 边缘图平均强度低于它 = 有底没内容（阈值口径，见下）
    "edge_frames": 8,        # 连续多少帧记一段
    "margin_ratio": 0.035,   # 四边安全区占总宽/高的比例
    "margin_dark": 20.0,     # 比它暗的像素算「墨色」
    "margin_frac": 0.25,     # 边带内墨色像素占比超过它才记（见下方「与上游的差异」）
    "margin_frames": 3,      # 连续多少帧记一段
    "width": 480,            # 归一化宽度
}

    # 与上游（dsh-drawai qa.js）的两处刻意差异，别「对齐」回去：
# 1. 上游压边判据是「边带内 YMIN < 170」，只要有一个像素偏暗就命中。
#    我们模板是深色底（Backdrop 径向光 + 网格 + 暗角），整幅 YMIN 常年 < 60，
#    照抄会让每部片子的每条边都 WARN，等于没有这道闸门。
#    这里改成「边带内暗于 20 的像素占比 > 25%」：装饰底纹是稀疏像素，
#    压边是成片色块。阈值用合成帧定标：暗渐变底（Y 从 20 起步）四边实测
#    0%（顶/左）~50%（底/右，渐变末端才暗），真正压边的色块 >95%。
#    所以 margin_dark 必须压到背景亮度之下，否则暗底本身就把整条边喂给判据。
# 2. 上游把呆帧/黑场交给 ffmpeg 的 freezedetect/blackdetect，本脚本吃 PNG 序列，
#    用帧间差 + 亮度自己算，阈值语义对齐但实现独立，ffmpeg 不再是硬依赖。


def frame_no(p: Path) -> int:
    nums = re.findall(r"\d+", p.stem)
    return int(nums[-1]) if nums else 10**9


def runs(flags: list[bool], min_len: int) -> list[tuple[int, int]]:
    """连续 True 区段 [start, end)，只保留长度 >= min_len 的。"""
    out = []
    start = -1
    for i in range(len(flags) + 1):
        if i < len(flags) and flags[i]:
            if start < 0:
                start = i
            continue
        if start >= 0:
            if i - start >= min_len:
                out.append((start, i))
            start = -1
    return out


def load_stats(path: Path, width: int, margin_ratio: float, margin_dark: float) -> dict:
    """一帧的全部统计量：只解码一次，灰度矩阵算亮度/极差/压边，sobel 算边密度。"""
    im = Image.open(path)
    with im:
        im = im.convert("L")
        if im.width != width:
            im = im.resize((width, max(2, round(im.height * width / im.width / 2) * 2)), Image.LANCZOS)
        a = np.asarray(im, dtype=np.uint8)
        if a.shape[0] < 2 or a.shape[1] < 2:
            raise ValueError(f"{path} 归一化后只有 {a.shape[1]}×{a.shape[0]}，无法做相邻帧/边缘分析")
    # 灰度保留 uint8：60 秒×30 帧×480×270 常驻约 233MB，而不是 float32 的四倍。
    h, w = a.shape

    # Sobel 边密度：等价于 ffmpeg edgedetect 的「边缘图 YAVG」——
    # 背景接近 0、边缘接近高值，全图均值即「这帧有多少结构」。
    # 必须先过阈值再取均值：直接平均梯度的话，平滑渐变底处处有微弱梯度，
    # 均值能到 1~3，把「有底没内容」全盖过去（edgedetect 的 low=0.08/high=0.2
    # 就是在干这个抑制）。这里在 0~255 量纲下取 ≈20，对齐 high=0.2 的强度口径。
    # 过了阈值之后 edge_min 的量纲跟上游就不一样了，不能照抄 1.5：
    # 实测「纯渐变底」0.000、「渐变底 + 文字 + 一个移动色块」0.25~0.35，
    # 所以阈值取 0.1——上游的 1.5 是它自己「未抑制梯度」口径下的值。
    gx = np.zeros(a.shape, dtype=np.int16)
    gy = np.zeros(a.shape, dtype=np.int16)
    gx[:, 1:-1] = a[:, 2:] - a[:, :-2]
    gy[1:-1, :] = a[2:, :] - a[:-2, :]
    edge = np.hypot(gx, gy) / 4.0  # 归一到 0~255 量纲
    edge = np.where(edge >= 20.0, edge, 0.0)

    r = margin_ratio
    mx = max(1, int(round(w * r)))
    my = max(1, int(round(h * r)))
    dark = a < margin_dark
    margins = {
        "left": float(dark[:, :mx].mean()),
        "right": float(dark[:, -mx:].mean()),
        "top": float(dark[:my, :].mean()),
        "bottom": float(dark[-my:, :].mean()),
    }
    return {
        "mean": float(a.mean()),
        "min": float(a.min()),
        "max": float(a.max()),
        "edge": float(edge.mean()),
        # 只留 8 位灰度做相邻帧差；Sobel 矩阵只取均值，不随整段常驻。
        # 60s×30fps、480 宽时灰度约 233 MB；若同时留 float32 灰度+梯度会超过 1.8 GB。
        "gray": a,
        "margins": margins,
    }


def extract_with_ffmpeg(video: Path, dest: Path, width: int) -> tuple[bool, str]:
    exe = shutil.which("ffmpeg")
    if not exe:
        return False, "PATH 里没有 ffmpeg"
    dest.mkdir(parents=True, exist_ok=True)
    cmd = [
        exe, "-hide_banner", "-loglevel", "error", "-y",
        "-i", str(video),
        "-vf", f"scale={width}:-2",
        "-fps_mode", "passthrough",
        str(dest / "f%05d.png"),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=600)
    except Exception as exc:  # noqa: BLE001
        return False, f"ffmpeg 调用失败：{exc}"
    if proc.returncode != 0:
        return False, f"ffmpeg 退出码 {proc.returncode}：{(proc.stderr or '').strip()[:300]}"
    return True, ""


def main() -> int:
    ap = argparse.ArgumentParser(description="帧序列体检（黑场/呆帧/闪烁/空白/空画面/压边）")
    ap.add_argument("root", help="片子工程目录（含 timing.json），或帧目录本身")
    ap.add_argument("--dir", help="帧目录（默认 <root>/out/frames）")
    ap.add_argument("--video", help="成片路径：给了就用 ffmpeg 抽帧到临时目录")
    ap.add_argument("--pattern", default="*.png", help="帧文件名过滤（默认 *.png）")
    ap.add_argument("--fps", type=float, help="帧率；不给就读 timing.json，再没有就 30")
    ap.add_argument("--timing", help="timing.json 路径（默认 <root>/timing.json）")
    ap.add_argument("--step", type=float, default=0,
                    help="稀疏采样时每帧间隔秒数（stills -Step 抽的帧必须给，否则时长全算错）")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    for key, val in DEFAULTS.items():
        if key == "width":
            continue
        ap.add_argument(f"--{key.replace('_', '-')}", type=float, default=val, help=f"默认 {val}")
    args = ap.parse_args()

    numeric = {k: v for k, v in vars(args).items() if k in DEFAULTS and k != "width"}
    numeric.update(fps=args.fps if args.fps is not None else 30.0, step=args.step)
    for name, value in numeric.items():
        if not math.isfinite(value):
            ap.error(f"--{name.replace('_', '-')} 必须是有限数")
    if args.fps is not None and args.fps <= 0:
        ap.error("--fps 必须大于 0")
    if args.step < 0:
        ap.error("--step 不能小于 0")
    if args.freeze_seconds <= 0 or args.black_seconds <= 0:
        ap.error("freeze-seconds / black-seconds 必须大于 0")
    for name in ("empty_frames", "edge_frames", "margin_frames"):
        value = numeric[name]
        if value < 1 or value != int(value):
            ap.error(f"--{name.replace('_', '-')} 必须是正整数")
    if not 0 < args.margin_ratio < 0.5 or not 0 <= args.margin_frac <= 1:
        ap.error("margin-ratio 必须在 0~0.5 之间，margin-frac 必须在 0~1 之间")

    if np is None:
        print("[ERROR] 缺少 numpy：pip install numpy", file=sys.stderr)
        return 2

    root = Path(args.root)
    if not root.is_dir():
        print(f"[ERROR] 目录不存在：{root}", file=sys.stderr)
        return 2

    # fps 的取值顺序：命令行 > timing.json > 30。稀疏采样时 fps 只用于换算秒数。
    fps = args.fps
    timing_path = Path(args.timing) if args.timing else root / "timing.json"
    if timing_path.is_file():
        try:
            timing = json.loads(timing_path.read_text(encoding="utf-8-sig"))
            if not fps:
                fps = float(timing.get("fps") or 30)
        except Exception as exc:  # noqa: BLE001
            print(f"[ERROR] 读不了 timing.json：{timing_path}：{exc}", file=sys.stderr)
            return 2
    if not math.isfinite(fps) or fps <= 0:
        print("[ERROR] timing.json 的 fps 必须是大于 0 的有限数", file=sys.stderr)
        return 2
    fps = fps or 30.0
    # step 给了就以它为准：抽帧间隔 > 1/fps 时，「连续 N 帧」的时长口径必须按 step 算
    frame_seconds = args.step if args.step > 0 else 1.0 / fps

    tmpdir: Path | None = None
    if args.video:
        video = Path(args.video)
        if not video.is_file():
            print(f"[ERROR] 找不到成片：{video}", file=sys.stderr)
            return 2
        scratch = root / "out"
        try:
            scratch.mkdir(parents=True, exist_ok=True)
            tmpdir = Path(tempfile.mkdtemp(prefix=".check-frames-", dir=scratch))
        except OSError as exc:
            print(f"[ERROR] 建不了抽帧临时目录：{scratch}：{exc}", file=sys.stderr)
            return 2
        ok, why = extract_with_ffmpeg(video, tmpdir, int(DEFAULTS["width"]))
        if not ok:
            print(f"[SKIP] 抽不了帧：{why}", file=sys.stderr)
            shutil.rmtree(tmpdir, ignore_errors=True)
            return 3
        frames_dir = tmpdir
        pattern = "*.png"
    else:
        frames_dir = Path(args.dir) if args.dir else root / "out" / "frames"
        pattern = args.pattern

    try:
        if not frames_dir.is_dir():
            print(f"[SKIP] 没有帧目录：{frames_dir}", file=sys.stderr)
            print("先抽帧：stills.cmd . -Step 0.2，或给 --video 让 ffmpeg 抽", file=sys.stderr)
            return 3
        files = sorted((p for p in frames_dir.iterdir() if p.suffix.lower() in EXTS and p.match(pattern)),
                       key=frame_no)
        if len(files) < 3:
            print(f"[SKIP] {frames_dir} 里只有 {len(files)} 张帧，至少 3 张才检得了闪烁", file=sys.stderr)
            return 3

        # 帧间差、持续秒数和「前后一帧」都以连续编号为前提。缺帧不能悄悄当下一帧，
        # 否则 f00001 与 f00100 之间也会被误判成单帧闪烁。
        numbers = [frame_no(p) for p in files]
        if any(n == 10**9 for n in numbers):
            print("[ERROR] 帧文件名末尾必须有数字编号，才能确认序列连续", file=sys.stderr)
            return 2
        gaps = [(files[i - 1].name, files[i].name) for i in range(1, len(numbers))
                if numbers[i] != numbers[i - 1] + 1]
        if gaps:
            shown = "、".join(f"{a} → {b}" for a, b in gaps[:5])
            print(f"[ERROR] 帧号不连续：{shown}；补齐缺帧或重新抽成连续序列", file=sys.stderr)
            return 2

        try:
            stats = [load_stats(p, int(DEFAULTS["width"]), args.margin_ratio, args.margin_dark) for p in files]
        except (OSError, ValueError) as exc:
            print(f"[ERROR] 帧图片读取失败：{exc}", file=sys.stderr)
            return 2
        shapes = {s["gray"].shape for s in stats}
        if len(shapes) != 1:
            print(f"[ERROR] 帧尺寸/宽高比不一致：{sorted(shapes)}；先统一序列再检", file=sys.stderr)
            return 2
        n = len(stats)
        sec = lambda i: round(i * frame_seconds, 2)  # noqa: E731

        errors: list[str] = []
        warns: list[str] = []
        report: dict = {"frames": n, "fps": fps, "frameSeconds": round(frame_seconds, 4),
                        "dir": str(frames_dir), "black": [], "freeze": [], "flash": [],
                        "blank": [], "content": [], "margin": {}}

        # ---- 1. 黑场：整帧又暗又平，最亮像素也起不来 ----
        black_flags = [s["mean"] < args.black_mean and s["max"] < args.black_max for s in stats]
        black_reported = [False] * n
        for a, b in runs(black_flags, 1):
            if (b - a) * frame_seconds >= args.black_seconds:
                black_reported[a:b] = [True] * (b - a)
                report["black"].append({"from": sec(a), "to": sec(b - 1), "frames": b - a})
                errors.append(f"黑场 {sec(a)}s ~ {sec(b - 1)}s（{b - a} 帧）：整段纯黑，那一镜是不是没渲出来")

        # ---- 2. 呆帧：与前一帧几乎一样 ----
        still = [False] * n
        for i in range(1, n):
            diff = float(np.abs(stats[i]["gray"].astype(np.int16) - stats[i - 1]["gray"]).mean())
            still[i] = diff < 0.05
        for a, b in runs(still, 1):
            seconds = (b - a) * frame_seconds
            if seconds >= args.freeze_seconds:
                report["freeze"].append({"from": sec(a - 1), "to": sec(b - 1), "seconds": round(seconds, 2)})
                msg = f"呆帧 {sec(a - 1)}s 起持续 {seconds:.1f}s：画面没动"
                if seconds >= args.freeze_seconds * 2:
                    errors.append(msg + "（超过 2 倍阈值，不是设计留白）")
                else:
                    warns.append(msg + "（设计留白可以放过，漏了动画就得修）")

        # ---- 3. 闪烁：单帧脉冲，前后帧彼此接近 ----
        for i in range(1, n - 1):
            before, here, after = stats[i - 1]["mean"], stats[i]["mean"], stats[i + 1]["mean"]
            if (abs(here - before) > args.flash_delta
                    and abs(here - after) > args.flash_delta
                    and abs(before - after) < args.flash_restore):
                report["flash"].append({"frame": i, "t": sec(i), "yavg": round(here, 2)})
        if report["flash"]:
            warns.append(f"闪烁 {len(report['flash'])} 帧：单帧亮度突变又复原"
                         f"（{', '.join(str(f['t']) + 's' for f in report['flash'][:8])}）——转场或特效漏帧")

        # ---- 4. 空白：近乎纯色 ----
        blank_flags = [(s["max"] - s["min"]) < args.empty_delta for s in stats]
        blank_reported = [False] * n
        for a, b in runs(blank_flags, int(args.empty_frames)):
            blank_reported[a:b] = [True] * (b - a)
            report["blank"].append({"from": sec(a), "to": sec(b - 1), "frames": b - a})
            warns.append(f"空白画面 {sec(a)}s ~ {sec(b - 1)}s：亮度极差 < {args.empty_delta}，近乎纯色")

        # ---- 5. 空画面：有渐变底但没结构；已被黑场/空白覆盖的段不再重复报 ----
        edge_flags = [s["edge"] < args.edge_min for s in stats]
        for a, b in runs(edge_flags, int(args.edge_frames)):
            # 只剔除真正已判黑场/空白的帧，剩下无结构渐变仍要报；不能因一端重叠
            # 就把整个「8 帧纯色 + 12 帧渐变」区段都吞掉。
            covered = [blank_reported[i] or black_reported[i] for i in range(a, b)]
            for c, d in runs([not x for x in covered], int(args.edge_frames)):
                aa, bb = a + c, a + d
                span = (sec(aa), sec(bb - 1))
                edge_val = round(min(s["edge"] for s in stats[aa:bb]), 2)
                report["content"].append({"from": span[0], "to": span[1], "frames": bb - aa, "edge": edge_val})
                warns.append(f"空画面 {span[0]}s ~ {span[1]}s：边密度 {edge_val} < {args.edge_min}，有底色没内容")

        # ---- 6. 压边：四边安全区里成片墨色 ----
        # 黑场帧整条边都是墨色，报出来就是「每段黑场附赠四条压边」——先剔掉。
        for side in ("left", "right", "top", "bottom"):
            flags = [(not black_flags[i]) and stats[i]["margins"][side] > args.margin_frac
                     for i in range(n)]
            segs = []
            for a, b in runs(flags, int(args.margin_frames)):
                frac = round(max(s["margins"][side] for s in stats[a:b]), 3)
                segs.append({"from": sec(a), "to": sec(b - 1), "frames": b - a, "frac": frac})
            if segs:
                report["margin"][side] = segs
                warns.append(f"压边（{side}）{len(segs)} 段：安全区内墨色像素占比 > {args.margin_frac}"
                             f"（首段 {segs[0]['from']}s 起）——文字或元素压到画面边缘")

        if args.json:
            report["errors"] = errors
            report["warnings"] = warns
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return 1 if errors else 0

        print(f"目录：{frames_dir}    帧：{n} 张    间隔 {frame_seconds * 1000:.0f}ms")
        print(f"黑场 {len(report['black'])} 段 / 呆帧 {len(report['freeze'])} 段 / "
              f"闪烁 {len(report['flash'])} 帧 / 空白 {len(report['blank'])} 段 / "
              f"空画面 {len(report['content'])} 段 / 压边 {len(report['margin'])} 边")
        if warns:
            print(f"\n[WARN] {len(warns)} 条")
            for w in warns:
                print(f"  - {w}")
        if errors:
            print(f"\n[ERROR] {len(errors)} 条")
            for e in errors:
                print(f"  - {e}")
        print(f"\n结果：{len(errors)} ERROR / {len(warns)} WARN")
        return 1 if errors else 0
    finally:
        if tmpdir:
            shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
