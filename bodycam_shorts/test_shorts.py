"""python -m unittest test_shorts  (가짜 녹화를 만들어 전체 흐름을 확인, 실제 업로드 없음)"""
import os
import re
import subprocess
import tempfile
import time
import unittest
import wave
from pathlib import Path
from unittest import mock

import numpy as np

import shorts


def make_recording(path, seconds, shots, size="1280x720"):
    rng = np.random.default_rng(1)
    rate = 48000
    t = np.arange(seconds * rate) / rate
    x = rng.normal(0, 0.004, t.size) + 0.05 * np.sin(2 * np.pi * 150 * t) * (np.sin(2 * np.pi * 0.5 * t) > 0)
    decay = np.exp(-np.arange(int(0.12 * rate)) / (0.03 * rate))
    for s in shots:
        i = int(s * rate)
        x[i:i + decay.size] += 0.6 * decay * rng.normal(0, 1, decay.size)
    wav = path.with_suffix(".wav")
    with wave.open(str(wav), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate)
        w.writeframes((np.clip(x, -1, 1) * 32767).astype("<i2").tobytes())
    subprocess.run([shorts.ffmpeg(), "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=s={size}:r=30:d={seconds}",
                    "-i", str(wav), "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", str(path)], check=True)
    wav.unlink()
    os.utime(path, (time.time() - 999,) * 2)


class Pipeline(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        for name, value in {"STATE": self.dir / "state.json", "OUTPUT": self.dir / "output",
                            "CONFIG": self.dir / "config.json"}.items():
            p = mock.patch.object(shorts, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.cfg = shorts.load_config()

    def test_long_recording(self):
        shots = [40 + i * 0.4 for i in range(10)] + [120 + i * 0.3 for i in range(20)] + [80]
        rec = self.dir / "녹화 1.mp4"
        make_recording(rec, 180, shots)
        found = shorts.find_shots(shorts.audio_levels(rec))
        self.assertAlmostEqual(len(found), len(shots), delta=3)

        state = shorts.load_state()
        entry = shorts.process_source(rec, self.cfg, state)
        self.assertEqual(entry["status"], "done")
        clips = entry["clips"]
        self.assertEqual(len(clips), 2)
        self.assertTrue(clips[0]["start"] <= 115.2 and clips[0]["start"] + clips[0]["length"] >= 126)
        self.assertTrue(clips[1]["start"] <= 40 and clips[1]["start"] + clips[1]["length"] >= 44)
        info = subprocess.run([shorts.ffmpeg(), "-i", clips[0]["file"]], capture_output=True).stderr.decode()
        self.assertRegex(info, r"1080x1920")
        self.assertIn("Audio: aac", info)
        self.assertAlmostEqual(shorts.media_duration(clips[0]["file"]), clips[0]["length"], delta=0.2)

        # 하루 한도, 재시작 후 중복 업로드 방지
        self.cfg["max_uploads_per_day"] = 1
        with mock.patch.object(shorts, "youtube"), \
             mock.patch.object(shorts, "upload", side_effect=[{"id": "a"}, {"id": "b"}]) as up:
            shorts.upload_pending(self.cfg, state)
            state = shorts.load_state()
            shorts.upload_pending(self.cfg, state)
            self.assertEqual(up.call_count, 1)
            self.cfg["max_uploads_per_day"] = 5
            shorts.upload_pending(self.cfg, state)
            shorts.upload_pending(self.cfg, state)
            self.assertEqual(up.call_count, 2)

    def test_blocked_upload_keeps_clip(self):
        rec = self.dir / "r.mp4"
        make_recording(rec, 5, [2])
        state = shorts.load_state()
        clip = shorts.process_source(rec, self.cfg, state)["clips"][0]
        self.assertAlmostEqual(clip["length"], 5, delta=0.2)  # 짧은 리플레이는 통째로
        with mock.patch.object(shorts, "youtube", side_effect=shorts.UploadBlocked("x")):
            self.assertEqual(shorts.upload_pending(self.cfg, state), "x")
        self.assertEqual(clip["status"], "rendered")

    def test_quiet_recording_has_no_clip(self):
        rec = self.dir / "q.mp4"
        make_recording(rec, 70, [])
        self.assertEqual(shorts.pick_clips(rec, self.cfg), [])

    def test_broken_file_gives_up(self):
        rec = self.dir / "broken.mp4"
        rec.write_bytes(b"nope")
        state = shorts.load_state()
        for _ in range(3):
            entry = shorts.process_source(rec, self.cfg, state)
        self.assertEqual(entry["status"], "failed")

    def test_overlap_and_limits(self):
        rng = np.random.default_rng(0)
        for _ in range(200):
            shots = np.sort(rng.uniform(0, 300, rng.integers(0, 200)))
            clips = shorts.find_highlights(shots, 300, 45, 4, 6)
            for s, n in clips:
                self.assertTrue(s >= 0 and n <= 45.01 and s + n <= 300.01)
            clips.sort()
            for a, b in zip(clips, clips[1:]):
                self.assertLessEqual(a[0] + a[1], b[0] + 0.02)

    def test_title(self):
        self.cfg["titles"] = ["<{n}>" + "가" * 200]
        title = shorts.make_metadata(self.cfg, 7, "2026-01-01")["snippet"]["title"]
        self.assertTrue(re.match("7가", title) and len(title) == 100)


if __name__ == "__main__":
    unittest.main()
