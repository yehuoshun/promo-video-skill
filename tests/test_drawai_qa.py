"""DrawAI 方法移植的回归测试；不需要真实视频或 ffmpeg。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
import wave
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts-win"
sys.path.insert(0, str(SCRIPTS))
import check_audio  # noqa: E402
import check_frames  # noqa: E402
import retro  # noqa: E402


class TempDirTest(unittest.TestCase):
    def setUp(self):
        # 本工作区要求临时产物进根 tmp；其他机器未设变量时用 Python 默认。
        parent = os.environ.get("PROMO_TEST_TMP") or None
        if parent:
            Path(parent).mkdir(parents=True, exist_ok=True)
        self._tmp = tempfile.TemporaryDirectory(dir=parent)
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def frames(self, values, name="frames"):
        path = self.root / name
        path.mkdir()
        for i, kind in enumerate(values):
            if isinstance(kind, int):
                im = Image.new("L", (480, 270), kind)
            else:
                im = Image.new("RGB", (480, 270), (18, 20, 28))
                dr = ImageDraw.Draw(im)
                dr.rectangle((50, 70, 150, 180), fill=(80, 130, 200))
                dr.text((180, 100), "moving text", fill=(240, 240, 240))
                dr.rectangle((20 + (i % 100), 200, 60 + (i % 100), 240), fill=(240, 140, 70))
            im.save(path / f"f{i:05d}.png")
        return path

    def run_frames(self, path, *extra):
        return subprocess.run(
            [sys.executable, str(SCRIPTS / "check_frames.py"), str(self.root),
             "--dir", str(path), "--fps", "10", "--json", *extra],
            capture_output=True, text=True, encoding="utf-8", check=False,
        )


class FrameQaTest(TempDirTest):
    def test_runs_returns_half_open_segments(self):
        self.assertEqual(check_frames.runs([False, True, True, False, True], 2), [(1, 3)])

    def test_moving_dark_design_has_no_false_positive(self):
        proc = self.run_frames(self.frames(["moving"] * 30))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        report = json.loads(proc.stdout)
        self.assertEqual(report["errors"], [])
        self.assertEqual(report["warnings"], [])

    def test_black_freeze_flash_blank_and_margin_are_detected(self):
        values = ["moving"] * 5 + [0] * 4 + ["moving"] * 2 + [230] + ["moving"] * 2
        values += [125] * 9 + ["moving"] * 3
        path = self.frames(values)
        # 真正压到左边的大色块，避免把深色设计底误当压边。
        for i in range(23, 26):
            p = path / f"f{i:05d}.png"
            im = Image.open(p).convert("RGB")
            ImageDraw.Draw(im).rectangle((0, 0, 20, 269), fill=(0, 0, 0))
            im.save(p)
        proc = self.run_frames(path, "--black-seconds", "0.3", "--freeze-seconds", "0.3")
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        report = json.loads(proc.stdout)
        self.assertTrue(report["black"])
        self.assertTrue(report["freeze"])
        self.assertTrue(report["flash"])
        self.assertTrue(report["blank"])
        self.assertIn("left", report["margin"])

    def test_empty_gradient_is_not_confused_with_blank(self):
        path = self.root / "gradient"
        path.mkdir()
        for i in range(9):
            row = np.linspace(80, 120, 270, dtype=np.uint8)[:, None]
            Image.fromarray(np.repeat(row, 480, axis=1)).save(path / f"f{i:05d}.png")
        proc = self.run_frames(path)
        report = json.loads(proc.stdout)
        self.assertTrue(report["content"])
        self.assertFalse(report["blank"])

    def test_missing_frames_is_skip_not_pass(self):
        proc = self.run_frames(self.root / "missing")
        self.assertEqual(proc.returncode, 3)

    def test_frame_number_gap_is_input_error_not_flash(self):
        path = self.frames(["moving", 240, "moving"])
        (path / "f00002.png").rename(path / "f00100.png")
        proc = self.run_frames(path)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("帧号不连续", proc.stderr)

    def test_gradient_after_blank_is_still_reported(self):
        path = self.frames([125] * 8)
        for i in range(8, 20):
            row = np.linspace(80, 120, 270, dtype=np.uint8)[:, None]
            Image.fromarray(np.repeat(row, 480, axis=1)).save(path / f"f{i:05d}.png")
        report = json.loads(self.run_frames(path).stdout)
        self.assertEqual(len(report["blank"]), 1)
        self.assertEqual(report["content"][0]["frames"], 12)

    def test_invalid_fps_and_broken_image_fail_clearly(self):
        path = self.frames(["moving"] * 3)
        self.assertEqual(self.run_frames(path, "--fps", "nan").returncode, 2)
        (path / "f00003.png").write_bytes(b"not an image")
        proc = self.run_frames(path)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("帧图片读取失败", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)


class AudioAndRetroTest(TempDirTest):
    def test_periodic_grid_is_more_confident_than_noise(self):
        hop = 0.01
        env = np.zeros(3000, dtype=float)
        env[50::50] = 1.0
        periodic = check_audio.detect_grid(env, hop)
        noise = check_audio.detect_grid(np.random.default_rng(42).random(3000), hop)
        self.assertAlmostEqual(periodic[0], 0.5, places=2)
        self.assertGreater(periodic[3], 1.5)
        self.assertLess(noise[3], 1.5)

    def test_alternating_strong_weak_beats_keep_the_fundamental(self):
        env = np.zeros(6000, dtype=float)
        env[50::100] = 1.0
        env[100::100] = 0.2
        self.assertAlmostEqual(check_audio.detect_grid(env, 0.01)[0], 0.5, places=2)
        only_strong = np.zeros(6000, dtype=float)
        only_strong[50::100] = 1.0
        self.assertAlmostEqual(check_audio.detect_grid(only_strong, 0.01)[0], 1.0, places=2)

    def test_low_confidence_main_flow_does_not_hard_fail_bpm(self):
        rng = np.random.default_rng(42)
        samples = (rng.uniform(-0.1, 0.1, 8000 * 8) * 32767).astype("<i2")
        wav = self.root / "noise.wav"
        with wave.open(str(wav), "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(8000)
            out.writeframes(samples.tobytes())
        proc = subprocess.run(
            [sys.executable, str(SCRIPTS / "check_audio.py"), str(wav), "--bpm", "120"],
            capture_output=True, text=True, encoding="utf-8", check=False)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("节拍可信度不足", proc.stdout)
        self.assertIn("0 ERROR", proc.stdout)

    def test_same_failure_three_rounds_and_latest_two(self):
        runs = []
        for detail in ("same reason", "same reason", "other", "same reason", "same reason"):
            runs.append({"gates": [{"name": "成片", "status": "ERROR", "detail": detail}]})
        out = self.root / "out"
        out.mkdir()
        (out / "verify-log.jsonl").write_text(
            "".join(json.dumps(x) + "\n" for x in runs), encoding="utf-8")
        facts = retro.gate_facts(self.root)
        self.assertEqual(len(facts["repeated"]), 1)
        self.assertEqual(facts["repeated"][0]["rounds"], [1, 2, 4, 5])
        self.assertIsNone(facts["repeated"][0]["trigger"])
        self.assertTrue(facts["repeated"][0]["last_two"])

        runs.insert(2, runs[1])
        (out / "verify-log.jsonl").write_text(
            "".join(json.dumps(x) + "\n" for x in runs), encoding="utf-8")
        facts = retro.gate_facts(self.root)
        self.assertEqual(facts["repeated"][0]["trigger"], 3)

    def test_legacy_count_only_details_are_not_claimed_as_same_cause(self):
        runs = [{"gates": [{"name": "成片", "status": "ERROR", "detail": "1 个错误"}]}
                for _ in range(3)]
        out = self.root / "out"
        out.mkdir()
        (out / "verify-log.jsonl").write_text(
            "".join(json.dumps(x) + "\n" for x in runs), encoding="utf-8")
        self.assertEqual(retro.gate_facts(self.root)["repeated"], [])


if __name__ == "__main__":
    unittest.main()
