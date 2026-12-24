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


def make_recording(path, seconds, flashes=(), sounds=(), labels=(), camera_off=()):
    """flashes: 총구 화염 시각, sounds: 총소리 시각, labels: KILL 표시 시각, camera_off: (시작, 끝)"""
    rate, rng = 48000, np.random.default_rng(1)
    x = rng.normal(0, 0.004, seconds * rate)
    decay = np.exp(-np.arange(int(0.12 * rate)) / (0.03 * rate))
    for s in sounds:
        i = int(s * rate)
        x[i:i + decay.size] += 0.6 * decay * rng.normal(0, 1, decay.size)
    wav = path.with_suffix(".wav")
    with wave.open(str(wav), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate)
        w.writeframes((np.clip(x, -1, 1) * 32767).astype("<i2").tobytes())

    def box(x, y, w, h, color, a, b):
        return f"drawbox={x}:{y}:{w}:{h}:{color}:fill:enable='between(t,{a},{b})'"
    vf = [box(0, 0, 1280, 720, "0xC08050", f - 0.004, f + 0.008) for f in flashes]
    for a in labels:  # 1280x720 이라 1440p 표시의 절반 크기
        vf.append(box(12, 12, 60, 24, "0x0B1118", a, a + 1.2))
        vf += [box(30 + 6 * i, 18, 3, 12, "0xFFE14A", a, a + 1.2) for i in range(4)]
    for a, b in camera_off:
        vf.append(box(0, 0, 1280, 720, "black", a, b))
        vf += [box(552 + 12 * i, 355, 5, 10, "0xC00000", a, b) for i in range(15)]
    subprocess.run([shorts.ffmpeg(), "-v", "error", "-y", "-f", "lavfi",
                    "-i", f"color=0x302820:s=1280x720:r=60:d={seconds}", "-i", str(wav),
                    "-vf", ",".join(vf) or "null", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "12",
                    "-pix_fmt", "yuv420p", "-c:a", "aac", str(path)], check=True)
    wav.unlink()
    os.utime(path, (time.time() - 999,) * 2)


class Pipeline(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        for name in ("STATE", "OUTPUT", "CONFIG", "KILL_LOG"):
            p = mock.patch.object(shorts, name, self.dir / name.lower())
            p.start()
            self.addCleanup(p.stop)
        self.cfg = shorts.load_config()

    def test_only_confirmed_kills_become_clips(self):
        rec = self.dir / "녹화 1.mp4"
        make_recording(rec, 50,
                       flashes=[15, 15.3, 40], sounds=[15, 15.3, 30],
                       labels=[5, 16.5, 31, 41], camera_off=[(8, 10), (18, 19)])
        self.assertEqual(shorts.find_presses(rec), [5, 16.6, 31, 41])
        clips = shorts.pick_clips(rec, self.cfg)
        # 5초: 아무것도 없음, 31초: 남의 총소리뿐, 41초: 소리 없는 번쩍임 -> 모두 무시
        self.assertEqual(len(clips), 1)
        clip = clips[0]
        self.assertAlmostEqual(clip["start"] + clip["kills"][0], 15.3, delta=0.05)
        self.assertTrue(10 < clip["start"] < 10.5)  # 로딩 화면 뒤부터
        self.assertTrue(17 < clip["start"] + clip["length"] < 18)  # 사망 화면 전까지

    def test_state_upload_and_limit(self):
        rec = self.dir / "r.mp4"
        make_recording(rec, 6, flashes=[3], sounds=[3], labels=[4])
        state = shorts.load_state()
        clip = shorts.process_source(rec, self.cfg, state)["clips"][0]
        info = subprocess.run([shorts.ffmpeg(), "-i", clip["file"]], capture_output=True).stderr.decode()
        self.assertIn("1080x1920", info)
        self.assertIn("Audio: aac", info)
        self.assertAlmostEqual(shorts.media_duration(clip["file"]), clip["length"], delta=0.2)
        with mock.patch.object(shorts, "youtube", side_effect=shorts.UploadBlocked("x")):
            self.assertEqual(shorts.upload_pending(self.cfg, state), "x")
        self.assertEqual(clip["status"], "rendered")
        entry = next(iter(state["sources"].values()))
        entry["clips"].append({**clip, "n": 2})
        shorts.save_state(state)
        self.cfg["max_uploads_per_day"] = 1
        with mock.patch.object(shorts, "youtube"), \
             mock.patch.object(shorts, "upload", side_effect=[{"id": "a"}, {"id": "b"}]) as up:
            for limit, calls in ((1, 1), (1, 1), (5, 2), (5, 2)):
                self.cfg["max_uploads_per_day"] = limit
                state = shorts.load_state()  # 재시작해도 중복 업로드 없음
                shorts.upload_pending(self.cfg, state)
                self.assertEqual(up.call_count, calls)

    def test_zoom_range(self):
        rec = self.dir / "b.mp4"
        make_recording(rec, 3)
        out = self.dir / "o.mp4"
        for zoom in (1, 3.2):
            self.cfg.update(zoom=zoom, kill_caption=False)
            shorts.render(rec, {"start": 0, "length": 1, "kills": []}, out, self.cfg)
            self.assertAlmostEqual(shorts.media_duration(out), 1, delta=0.2)

    def test_logged_press(self):
        rec = self.dir / "l.mp4"
        rec.write_bytes(b"x")
        os.utime(rec, (1000, 1000))
        shorts.KILL_LOG.write_text("100\n985.00\n1001\n")
        self.assertEqual(shorts.logged_presses(rec, 30), [15])

    def test_broken_file_gives_up(self):
        rec = self.dir / "broken.mp4"
        rec.write_bytes(b"nope")
        state = shorts.load_state()
        for _ in range(3):
            entry = shorts.process_source(rec, self.cfg, state)
        self.assertEqual(entry["status"], "failed")

    def test_grouping(self):
        kills = [(10, 11), (20, 21), (100, 100), (10, 11)]
        self.assertEqual(shorts.group_kills(kills, 45, 8, 5), [[(10, 11), (20, 21)], [(100, 100)]])

    def test_title(self):
        self.cfg["titles"] = ["<{n}>" + "가" * 200]
        title = shorts.make_metadata(self.cfg, 7, "2026-01-01")["snippet"]["title"]
        self.assertTrue(re.match("7가", title) and len(title) == 100)


if __name__ == "__main__":
    unittest.main()
