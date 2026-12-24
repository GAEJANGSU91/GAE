"""Bodycam 녹화 -> KILL 표시와 내 사격 확인 -> 킬 장면을 모아 1분 쇼츠 -> YouTube 업로드."""
import argparse
import datetime as dt
import json
import math
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import numpy as np

BASE = Path(__file__).resolve().parent
CONFIG, STATE, OUTPUT = BASE / "config.json", BASE / "state.json", BASE / "output"
FLUSH = BASE / "flush.flag"
CLIENT_SECRET, TOKEN = BASE / "client_secret.json", BASE / "token.json"
KILL_LOG, WATERMARK = BASE / "kills.log", BASE / "watermark.png"
SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]
VIDEO_EXT = {".mp4", ".mkv", ".mov"}
RATE, FRAME = 16000, 800  # 16kHz, 50ms 프레임
FPS = RATE / FRAME
FLASH = 0.35  # 내 총구 화염으로 인정할 밝아짐 비율 (시험 영상: 내 사격 0.5~0.6, 적 사격 0.25 이하)
MAX_ATTEMPTS = 3
POLL_SECONDS = 20
STABLE_SECONDS = 30


def log(msg):
    print(f"[{dt.datetime.now():%m-%d %H:%M:%S}] {msg}", flush=True)


# ---------- 설정 / 상태 ----------

def load_config():
    cfg = json.loads((BASE / "config.example.json").read_text("utf-8"))
    if CONFIG.exists():
        cfg.update(json.loads(CONFIG.read_text("utf-8-sig")))
    if cfg["privacy"] not in ("private", "unlisted", "public"):
        sys.exit('config.json 의 privacy 는 "private", "unlisted", "public" 중 하나여야 합니다.')
    if not 1 <= cfg["zoom"] <= 3.3:
        sys.exit("config.json 의 zoom 은 1.0 부터 3.3 사이여야 합니다.")
    if not 10 <= cfg["video_seconds"] <= 180:
        sys.exit("config.json 의 video_seconds 는 10 부터 180 사이여야 합니다.")
    if not cfg["title_hooks"] or not cfg["title_endings"]:
        sys.exit("config.json 의 title_hooks 와 title_endings 에 문구를 하나 이상 넣어주세요.")
    return cfg


def load_state():
    state = {"baseline_dir": None, "sources": {}, "videos": [], "counter": 0}
    if STATE.exists():
        state.update(json.loads(STATE.read_text("utf-8")))
    return state


def save_state(state):
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), "utf-8")
    os.replace(tmp, STATE)


# ---------- 하이라이트 탐지 ----------

def ffmpeg():
    found = shutil.which("ffmpeg")
    if found:
        return found
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


def has_audio(path):
    info = subprocess.run([ffmpeg(), "-hide_banner", "-i", str(path)],
                          capture_output=True).stderr.decode("utf-8", "replace")
    if "Video:" not in info:
        raise RuntimeError("영상을 읽을 수 없습니다 (녹화가 덜 끝났거나 손상된 파일)")
    return "Audio:" in info


def media_duration(path):
    """컨테이너 헤더의 길이(초). 헤더에 없으면 None."""
    info = subprocess.run([ffmpeg(), "-hide_banner", "-i", str(path)],
                          capture_output=True).stderr.decode("utf-8", "replace")
    for line in info.splitlines():
        if line.strip().startswith("Duration:"):
            value = line.split("Duration:")[1].split(",")[0].strip()
            if value != "N/A":
                h, m, s = value.split(":")
                return int(h) * 3600 + int(m) * 60 + float(s)
    return None


def audio_levels(path):
    """50ms 단위 고역 강조 음량(dB). 긴 녹화도 메모리에 다 올리지 않는다."""
    cmd = [ffmpeg(), "-v", "error", "-nostdin", "-i", str(path), "-map", "0:a:0", "-vn",
           "-ac", "1", "-ar", str(RATE), "-f", "s16le", "-"]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE)
    out, last = [], 0.0
    size = FRAME * 2 * 1200  # 1분
    while True:
        raw = proc.stdout.read(size)
        x = np.frombuffer(raw[:len(raw) // (FRAME * 2) * FRAME * 2], "<i2").astype(np.float32) / 32768
        if x.size:
            high = np.diff(x, prepend=last)  # 저음(발소리, 엔진음)보다 총성의 타격음을 강조
            last = x[-1]
            rms = np.sqrt(np.mean(high.reshape(-1, FRAME) ** 2, axis=1))
            out.append(20 * np.log10(rms + 1e-5))
        if len(raw) < size:
            break
    proc.stdout.close()
    if proc.wait() != 0:
        raise RuntimeError("소리를 읽을 수 없습니다 (녹화가 덜 끝났거나 손상된 파일)")
    return np.concatenate(out) if out else np.array([])


def read_frames(path, vf, w, h, start=None, length=None):
    """필터를 거친 작은 RGB 화면들을 한 장씩 돌려준다."""
    cmd = [ffmpeg(), "-v", "error", "-nostdin", "-hwaccel", "auto"]
    if start is not None:
        cmd += ["-ss", f"{start:.3f}", "-t", f"{length:.3f}"]
    cmd += ["-i", str(path), "-map", "0:v:0", "-an", "-vf", f"{vf},scale={w}:{h}:flags=area",
            "-pix_fmt", "rgb24", "-f", "rawvideo", "-"]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    size = w * h * 3
    while len(raw := proc.stdout.read(size)) == size:
        yield np.frombuffer(raw, np.uint8).reshape(h, w, 3).astype(np.int16)
    proc.stdout.close()
    if proc.wait() != 0:
        raise RuntimeError("화면을 읽을 수 없습니다 (녹화가 덜 끝났거나 손상된 파일)")


def has_kill_label(img):
    """왼쪽 위 구석에 '어두운 상자 + 노란 글씨' 표시가 있는지."""
    r, g, b = img[..., 0], img[..., 1], img[..., 2]
    yellow = (r > 150) & (g > 130) & (b < 120) & (r - b > 80)
    if yellow.sum() < 100:
        return False
    ys, xs = np.nonzero(yellow)
    y0, y1 = np.percentile(ys, [2, 98]).astype(int)
    x0, x1 = np.percentile(xs, [2, 98]).astype(int)
    if x1 - x0 < y1 - y0 or yellow[y0:y1 + 1, x0:x1 + 1].mean() < 0.2:
        return False
    # 글씨 양옆의 상자 배경은 어둡고 균일하다 (햇빛이나 노란 벽과 구별)
    pad = max(4, (y1 - y0) // 2)
    sides = np.concatenate([img[y0:y1 + 1, max(0, x0 - 2 * pad):max(0, x0 - 3)].reshape(-1, 3),
                            img[y0:y1 + 1, x1 + 4:x1 + 2 * pad].reshape(-1, 3)])
    return len(sides) > 0 and sides.mean() < 45 and sides.std() < 18


def find_presses(path):
    """KILL 표시가 나타난 시각(초) 목록."""
    fps, presses, run, last_seen = 5, [], 0, -99
    # 1440p 기준 256x115 픽셀 구석
    for i, img in enumerate(read_frames(path, f"fps={fps},crop=iw*0.1:ih*0.08:0:0", 256, 115)):
        if not has_kill_label(img):
            run = 0
            continue
        run += 1
        if run == 2 and i - last_seen > 2:  # 두 번 연속 보여야 인정
            presses.append((i - 1) / fps)
        if run >= 2:
            last_seen = i
    return presses


def logged_presses(path, duration):
    """화면에 표시가 안 찍힌 녹화용: killkey 가 적어둔 누른 시각을 영상 시각으로 바꾼다."""
    if not KILL_LOG.exists():
        return []
    begin = path.stat().st_mtime - duration
    times = [float(t) - begin for t in KILL_LOG.read_text("utf-8").split()]
    return [t for t in times if 0 <= t <= duration]


def find_own_shots(path, start, length, levels):
    """내가 쏜 시각 목록: 총구 화염으로 화면 전체가 한순간 번쩍이면서 동시에 큰 소리가 난 때.

    남이 쏘면 소리는 나도 화면 전체가 이만큼 밝아지지 않는다.
    """
    fps = 60
    red = np.array([f[..., 0].mean() for f in read_frames(path, f"fps={fps}", 160, 90, start, length)])
    loud = np.median(levels) + 8 if levels.size else None
    shots = []
    for i in range(3, len(red) - 3):
        around = np.r_[red[max(0, i - 6):i - 2], red[i + 3:i + 7]]
        if not around.size:
            continue
        base = np.median(around)
        if (red[i] - base) / (256 - base) < FLASH:
            continue
        t = start + i / fps
        if loud is not None:
            k = int(t * FPS)
            near = levels[max(0, k - 3):k + 4]
            if not near.size or near.max() < loud:
                continue
        if not shots or t - shots[-1] > 0.04:
            shots.append(t)
    return shots


def camera_off_times(path, start, length):
    """사망/로딩 화면(가운데 빨간 CAM DISCONNECTED 글씨)이 보이는 시각 목록."""
    fps, out = 10, []
    vf = f"fps={fps},crop=iw*0.3:ih*0.08:iw*0.35:ih*0.46"
    for i, img in enumerate(read_frames(path, vf, 192, 29, start, length)):
        r, g, b = img[..., 0], img[..., 1], img[..., 2]
        red = (r > 90) & (g < r * 0.35) & (b < r * 0.35)
        if 0.03 < red.mean() < 0.5 and red[:, :40].mean() < 0.02:
            out.append(start + i / fps)
    return out


def group_kills(kills, lead, tail, max_len):
    """장면이 서로 겹치는 킬은 한 장면으로 묶는다. kills 는 킬마다 (첫 발사, 마지막 발사)."""
    groups = []
    for first, last in sorted(set(kills)):
        if (groups and first - lead <= groups[-1][-1][1] + tail
                and last + tail - (groups[-1][0][0] - lead) <= max_len):
            groups[-1].append((first, last))
        else:
            groups.append([(first, last)])
    return groups


def pick_clips(path, cfg):
    """킬 장면 구간 [{start, length, kills}] (kills 는 클립 안에서의 킬 시각)."""
    audio = has_audio(path)
    duration = media_duration(path)
    levels = audio_levels(path) if audio else np.array([])
    if duration is None:
        duration = levels.size / FPS
    presses = find_presses(path) or logged_presses(path, duration)
    log(f"  KILL 표시 {len(presses)}개")
    kills, window = [], cfg["shot_window_seconds"]
    for press in presses:
        start = max(0.0, press - window)
        shots = find_own_shots(path, start, press - start + 0.2, levels)
        at = f"{int(press // 60)}:{press % 60:04.1f}"
        if shots:
            log(f"  {at} 직전 {window}초 안에 내 사격 {len(shots)}발 확인")
            kills.append((shots[0], shots[-1]))
        else:
            log(f"  {at} 직전 {window}초 안에 내가 쏜 흔적이 없어 무시")

    lead, tail = cfg["lead_seconds"], cfg["tail_seconds"]
    clips, previous_end = [], 0.0
    for group in group_kills(kills, lead, tail, cfg["video_seconds"]):
        first, last = group[0][0], group[-1][1]
        # 앞 장면과 같은 화면이 두 번 나오지 않게 한다
        start = max(0.0, first - lead, min(previous_end, first - 0.5))
        end = min(duration, last + tail, start + cfg["video_seconds"])
        for t in camera_off_times(path, start, end - start):
            if t < first:
                start = max(start, t + 0.3)
            elif t > last:
                end = min(end, max(t - 0.2, last + 0.5))
        clips.append({"start": round(start, 2), "length": round(end - start, 2),
                      "kills": [round(k[1] - start, 2) for k in group]})
        previous_end = end
    return clips


# ---------- 세로 영상 ----------

def render(src, clip, dst, cfg):
    dst.parent.mkdir(parents=True, exist_ok=True)
    # 구석의 성능 표시와 KILL 상자는 잘려 나간다
    look = f"crop=iw:ih*0.948:0:ih*0.052,eq=gamma={float(cfg['brightness'])}"
    video = (f"[0:v:0]{look},split[a][b];"
             "[a]scale=270:480:force_original_aspect_ratio=increase,crop=270:480,"
             "boxblur=12:2,eq=brightness=-0.1,scale=1080:1920,setsar=1[bg];"
             f"[b]crop=iw/{float(cfg['zoom'])}:ih,scale=1080:1920:force_original_aspect_ratio=decrease,setsar=1[fg];"
             "[bg][fg]overlay=(W-w)/2:(H-h)/2[base];")
    length = str(clip["length"])
    cmd = [ffmpeg(), "-v", "error", "-nostdin", "-y", "-ss", str(clip["start"]), "-t", length, "-i", str(src)]
    inputs, last, sound = 1, "base", "0:a:0"
    if cfg["watermark"] and WATERMARK.exists():
        cmd += ["-loop", "1", "-framerate", "60", "-t", length, "-i", str(WATERMARK)]
        video += (f"[{inputs}:v]scale={int(cfg['watermark_width'])}:-1,format=rgba,"
                  f"colorchannelmixer=aa={float(cfg['watermark_opacity'])}[mark];"
                  f"[{last}][mark]overlay=W-w-24:696[marked];")
        inputs, last = inputs + 1, "marked"
    if cfg["kill_text"]:
        cmd += ["-loop", "1", "-framerate", "60", "-t", length, "-i", str(BASE / "kill.png")]
        shown = "+".join(f"between(t,{k},{k + 1.8:.2f})" for k in clip["kills"])
        pop = "+".join(f"between(t,{k},{k + 0.15:.2f})*({k + 0.15:.2f}-t)*4" for k in clip["kills"])
        video += (f"[{inputs}:v]scale=w='trunc(iw*(1+{pop})/2)*2':h=-2:eval=frame[cap];"
                  f"[{last}][cap]overlay=x=(W-w)/2:y=330-h/2:enable='{shown}'[captioned];")
        inputs, last = inputs + 1, "captioned"
    if not has_audio(src):  # 이어 붙이려면 모든 장면에 소리 트랙이 있어야 한다
        cmd += ["-f", "lavfi", "-t", length, "-i", "anullsrc=r=48000:cl=stereo"]
        sound = f"{inputs}:a:0"
    video += f"[{last}]format=yuv420p[v]"
    tmp = dst.with_suffix(".part.mp4")
    cmd += ["-filter_complex", video, "-map", "[v]", "-map", sound,
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-r", "60",
            "-af", "loudnorm=I=-14:TP=-1.5", "-ar", "48000", "-ac", "2", "-c:a", "aac", "-b:a", "192k",
            "-t", str(clip["length"]), "-movflags", "+faststart", str(tmp)]
    done = subprocess.run(cmd, capture_output=True)
    if done.returncode:
        raise RuntimeError("변환 실패: " + done.stderr.decode("utf-8", "replace")[-500:])
    os.replace(tmp, dst)


def join(parts, dst):
    """같은 형식으로 만들어 둔 킬 장면들을 이어 붙인다."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    listing, tmp = dst.with_suffix(".txt"), dst.with_suffix(".part.mp4")
    lines = ["file '" + Path(p).resolve().as_posix().replace("'", "'\\''") + "'" for p in parts]
    listing.write_text("\n".join(lines), "utf-8")
    done = subprocess.run([ffmpeg(), "-v", "error", "-nostdin", "-y", "-f", "concat", "-safe", "0",
                           "-i", str(listing), "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
                           "-movflags", "+faststart", str(tmp)], capture_output=True)
    listing.unlink()
    if done.returncode:
        raise RuntimeError("합치기 실패: " + done.stderr.decode("utf-8", "replace")[-500:])
    os.replace(tmp, dst)


def split_into_videos(lengths, limit, flush=False):
    """장면 길이 목록을 순서대로 채워 영상별 장면 번호로 나눈다. 덜 찬 마지막 묶음은 flush 일 때만 포함."""
    videos, current, total = [], [], 0.0
    for i, length in enumerate(lengths):
        if current and total + length > limit:
            videos.append(current)
            current, total = [], 0.0
        current.append(i)
        total += length
        if total >= limit * 0.9:  # 거의 찼으면 다음 킬을 기다리지 않는다
            videos.append(current)
            current, total = [], 0.0
    return videos + ([current] if flush and current else [])


# ---------- 유튜브 ----------

class UploadBlocked(Exception):
    """지금은 어떤 영상도 올릴 수 없는 상태 (로그인 만료, 한도 초과 등)."""


def authorize():
    from google_auth_oauthlib.flow import InstalledAppFlow
    if not CLIENT_SECRET.exists():
        sys.exit(f"{CLIENT_SECRET} 파일이 없습니다. README 의 '유튜브 연결'을 먼저 해주세요.")
    flow = InstalledAppFlow.from_client_secrets_file(str(CLIENT_SECRET), SCOPES)
    creds = flow.run_local_server(port=0, access_type="offline", prompt="consent")
    TOKEN.write_text(creds.to_json(), "utf-8")
    log("유튜브 로그인 완료")


def youtube():
    from google.auth.exceptions import RefreshError, TransportError
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    if not TOKEN.exists():
        raise UploadBlocked("유튜브 로그인이 필요합니다: login.bat 을 실행하세요")
    creds = Credentials.from_authorized_user_file(str(TOKEN), SCOPES)
    if not creds.valid:
        try:
            creds.refresh(Request())
        except RefreshError:
            raise UploadBlocked("유튜브 로그인이 만료됐습니다: login.bat 을 다시 실행하세요") from None
        except TransportError:
            raise UploadBlocked("인터넷 연결을 확인하세요") from None
        TOKEN.write_text(creds.to_json(), "utf-8")
    return build("youtube", "v3", credentials=creds, cache_discovery=False)


def make_metadata(cfg, video):
    n = video["n"]
    # 앞 문구와 뒤 문구를 함께 돌려 모든 조합을 다 쓸 때까지 같은 제목이 나오지 않는다
    hooks, endings, i = cfg["title_hooks"], cfg["title_endings"], n - 1
    shift = i // math.lcm(len(hooks), len(endings))
    ending = endings[(i + shift) % len(endings)]
    if video["kills"] == 1:
        ending = ending.replace("{kills} Kills", "1 Kill")
    title = f"{hooks[i % len(hooks)]} | {ending} #shorts"
    title = title.replace("{date}", video["recorded"]).replace("{n}", str(n)).replace("{kills}", str(video["kills"]))
    title = title.replace("<", "").replace(">", "")[:100]
    return {
        "snippet": {"title": title, "description": cfg["video_description"],
                    "tags": cfg["video_tags"], "categoryId": "20", "defaultLanguage": "en"},  # 20 = 게임
        "status": {"privacyStatus": cfg["privacy"], "selfDeclaredMadeForKids": False},
    }


def upload(service, path, body):
    from googleapiclient.errors import HttpError
    from googleapiclient.http import MediaFileUpload
    media = MediaFileUpload(str(path), mimetype="video/mp4", chunksize=8 * 1024 * 1024, resumable=True)
    try:
        request = service.videos().insert(part="snippet,status", body=body, media_body=media)
        response = None
        while response is None:
            _, response = request.next_chunk(num_retries=5)
        return response
    except HttpError as e:
        # 400 은 이 영상/설정의 문제, 나머지(인증, 한도, 서버)는 나중에 다시 시도할 문제
        if e.resp.status == 400 and "uploadLimitExceeded" not in str(e):
            raise RuntimeError(f"유튜브가 거절함: {e}") from e
        raise UploadBlocked(f"유튜브 업로드 보류: {e}") from e
    except OSError as e:
        raise UploadBlocked(f"네트워크 오류: {e}") from e
    finally:
        media.stream().close()


# ---------- 처리 흐름 ----------

def source_key(path):
    st = path.stat()
    return f"{path}|{st.st_size}|{st.st_mtime_ns}"


def list_videos(folder):
    out = OUTPUT.resolve()
    return sorted((p for p in Path(folder).rglob("*")
                   if p.suffix.lower() in VIDEO_EXT and p.is_file() and out not in p.resolve().parents),
                  key=lambda p: p.stat().st_mtime)


def is_finished(path):
    """녹화 프로그램이 파일을 다 썼는지."""
    if time.time() - path.stat().st_mtime < STABLE_SECONDS:
        return False
    if os.name == "nt":
        try:
            os.rename(path, path)  # 다른 프로그램이 쓰는 중이면 Windows 가 거부한다
        except OSError:
            return False
    return True


def process_source(path, cfg, state):
    key = source_key(path)
    entry = state["sources"].setdefault(key, {"status": "new", "attempts": 0, "clips": []})
    if entry["status"] != "new":
        return entry
    log(f"분석: {path.name}")
    try:
        if not entry["clips"]:
            recorded = f"{dt.datetime.fromtimestamp(path.stat().st_mtime):%Y-%m-%d}"
            for clip in pick_clips(path, cfg):
                state["counter"] += 1
                n = state["counter"]
                entry["clips"].append({**clip, "recorded": recorded, "status": "planned",
                                       "file": str(OUTPUT / "kills" / f"kill_{recorded}_{n:04d}.mp4")})
            save_state(state)
        for clip in entry["clips"]:
            if clip["status"] == "planned":
                render(path, clip, Path(clip["file"]), cfg)
                clip["status"] = "ready"
                save_state(state)
                log(f"  킬 장면 저장: {clip['file']} ({clip['length']:.0f}초)")
        entry["status"] = "done"
    except (RuntimeError, OSError) as e:
        entry["attempts"] += 1
        if entry["attempts"] >= MAX_ATTEMPTS:
            entry["status"] = "failed"
        log(f"  오류({entry['attempts']}/{MAX_ATTEMPTS}): {e}")
    save_state(state)
    return entry


def build_videos(cfg, state, flush=False):
    """모아둔 킬 장면이 정한 길이만큼 차면 쇼츠 하나로 합친다."""
    ready = []
    for clip in (c for e in state["sources"].values() for c in e["clips"] if c["status"] == "ready"):
        if Path(clip["file"]).exists():
            ready.append(clip)
        else:  # 마음에 안 드는 장면을 지우면 쇼츠에 넣지 않는다
            clip["status"] = "deleted"
    groups = split_into_videos([c["length"] for c in ready], cfg["video_seconds"], flush)
    for group in groups:
        clips = [ready[i] for i in group]
        n = len(state["videos"]) + 1
        recorded = clips[-1]["recorded"]
        dst = OUTPUT / f"bodycam_{recorded}_{n:04d}.mp4"
        try:
            join([c["file"] for c in clips], dst)
        except (RuntimeError, OSError) as e:
            log(f"  {e}")
            return
        kills = sum(len(c["kills"]) for c in clips)
        state["videos"].append({"n": n, "recorded": recorded, "file": str(dst), "kills": kills,
                                "status": "rendered", "attempts": 0})
        for c in clips:
            c["status"] = "used"
        save_state(state)
        for c in clips:
            Path(c["file"]).unlink(missing_ok=True)
        log(f"쇼츠 완성: {dst} (킬 {kills}개, {sum(c['length'] for c in clips):.0f}초)")
    waiting = sum(c["length"] for c in ready) - sum(ready[i]["length"] for g in groups for i in g)
    return waiting


def upload_pending(cfg, state):
    """대기 중인 쇼츠를 하루 한도 안에서 업로드. 보류 사유가 있으면 문자열로 반환."""
    clips = state["videos"]
    today = f"{dt.date.today()}"
    room = cfg["max_uploads_per_day"] - sum(c.get("uploaded_on") == today for c in clips)
    pending = [c for c in clips if c["status"] == "rendered"]
    if not pending or room <= 0:
        return None
    try:
        service = youtube()
        for clip in pending[:room]:
            path = Path(clip["file"])
            if not path.exists():  # 마음에 안 드는 쇼츠를 지우면 업로드하지 않는다
                clip["status"] = "deleted"
                save_state(state)
                continue
            try:
                result = upload(service, path, make_metadata(cfg, clip))
            except RuntimeError as e:
                clip["attempts"] += 1
                if clip["attempts"] >= MAX_ATTEMPTS:
                    clip["status"] = "failed"
                save_state(state)
                log(f"  {e}")
                continue
            clip.update(status="uploaded", uploaded_on=today, video_id=result["id"])
            save_state(state)
            actual = result.get("status", {}).get("privacyStatus", cfg["privacy"])
            log(f"업로드 완료 ({actual}): https://youtube.com/shorts/{result['id']}")
            if actual != cfg["privacy"]:
                log(f"  주의: {cfg['privacy']} 로 요청했지만 유튜브가 {actual} 로 처리했습니다.")
    except UploadBlocked as e:
        return str(e)
    return None


def watch(cfg, state, include_existing):
    # 두 개가 동시에 돌면 같은 영상이 두 번 올라가므로 하나만 허용
    lock = socket.socket()
    try:
        lock.bind(("127.0.0.1", 47831))
    except OSError:
        sys.exit("이미 실행 중입니다.")
    if not cfg["watch_dir"]:
        sys.exit("녹화 폴더가 설정되지 않았습니다. setup.bat 을 먼저 실행하세요.")
    folder = Path(cfg["watch_dir"])
    if not folder.is_dir():
        sys.exit(f"녹화 폴더가 없습니다: {folder}")
    if state["baseline_dir"] != str(folder):
        # 처음 켰을 때 예전 녹화가 한꺼번에 올라가는 것을 막는다
        if not include_existing:
            old = list_videos(folder)
            for p in old:
                state["sources"].setdefault(source_key(p), {"status": "skipped", "attempts": 0, "clips": []})
            log(f"기존 영상 {len(old)}개는 건너뜁니다.")
        state["baseline_dir"] = str(folder)
        save_state(state)
    log(f"감시 중: {folder}  (업로드={cfg['upload']}, 공개범위={cfg['privacy']}, 종료=Ctrl+C)")
    retry_at, last_reason, last_waiting = 0, None, 0
    while True:
        try:
            for p in list_videos(folder):
                known = state["sources"].get(source_key(p))
                if (known is None or known["status"] == "new") and is_finished(p):
                    process_source(p, cfg, state)
        except OSError as e:  # 스캔 도중 파일이 지워지거나 드라이브가 빠진 경우
            log(f"폴더를 읽는 중 오류, 다시 시도합니다: {e}")
        flush = FLUSH.exists()
        waiting = build_videos(cfg, state, flush)
        if flush:
            FLUSH.unlink()
        if waiting and waiting != last_waiting:
            log(f"모인 킬 장면: {waiting:.0f}초 / {cfg['video_seconds']}초")
        last_waiting = waiting
        if cfg["upload"] and time.time() >= retry_at:
            reason = upload_pending(cfg, state)
            if reason:
                retry_at = time.time() + 600
                if reason != last_reason:
                    log(f"{reason} (10분마다 다시 시도)")
            last_reason = reason
        time.sleep(POLL_SECONDS)


def test(files, cfg):
    parts, lengths = [], []
    for path in files:
        log(f"분석: {path.name}")
        for clip in pick_clips(path, cfg):
            part = OUTPUT / "test" / f"{len(parts) + 1}.mp4"
            render(path, clip, part, cfg)
            parts.append(part)
            lengths.append(clip["length"])
    for i, group in enumerate(split_into_videos(lengths, cfg["video_seconds"], flush=True), 1):
        dst = OUTPUT / f"test_{dt.datetime.now():%H%M%S}_{i}.mp4"
        join([parts[k] for k in group], dst)
        log(f"쇼츠 완성: {dst} (장면 {len(group)}개, {sum(lengths[k] for k in group):.0f}초)")
    for part in parts:
        part.unlink()
    if not parts:
        log("쇼츠로 만들 킬을 찾지 못했습니다.")


def setup():
    cfg = load_config()
    videos = Path.home() / "Videos"
    guess = cfg["watch_dir"] or str(next((p for p in (videos / "Bodycam", videos / "BODYCAM") if p.is_dir()), ""))
    print("Bodycam 녹화가 저장되는 폴더를 입력하세요. 이 폴더의 새 영상이 모두 쇼츠 대상이 됩니다.")
    print("다른 게임이나 개인 영상이 섞이지 않는 전용 폴더여야 합니다.")
    answer = input(f"폴더 [{guess}]: ").strip().strip('"') or guess
    if not answer or not Path(answer).is_dir():
        sys.exit(f"폴더를 찾을 수 없습니다: {answer}")
    saved = json.loads(CONFIG.read_text("utf-8-sig")) if CONFIG.exists() else {}
    saved["watch_dir"] = str(Path(answer).resolve())
    CONFIG.write_text(json.dumps(saved, ensure_ascii=False, indent=2), "utf-8")
    print(f"저장했습니다: {CONFIG}")


def autostart():
    if os.name != "nt":
        sys.exit("Windows 전용 기능입니다.")
    target = Path(os.environ["APPDATA"]) / "Microsoft/Windows/Start Menu/Programs/Startup/bodycam_shorts.bat"
    target.write_text(f'@echo off\nstart "Bodycam Shorts" /min "{BASE / "run.bat"}"\n', encoding="oem")
    print(f"윈도우 시작 시 자동 실행됩니다. 해제하려면 이 파일을 지우세요:\n{target}")


def main():
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("setup", help="녹화 폴더 설정")
    sub.add_parser("login", help="유튜브 로그인")
    sub.add_parser("autostart", help="윈도우 시작 시 자동 실행")
    w = sub.add_parser("watch", help="폴더를 감시하며 자동 처리")
    w.add_argument("--include-existing", action="store_true", help="처음 실행 때 기존 영상도 처리")
    sub.add_parser("flush", help="1분이 안 찼어도 지금까지 모인 킬로 쇼츠 만들기")
    t = sub.add_parser("test", help="업로드 없이 영상들의 킬을 모아 쇼츠로 변환")
    t.add_argument("files", type=Path, nargs="+")
    args = ap.parse_args()

    if args.cmd == "setup":
        setup()
    elif args.cmd == "login":
        authorize()
    elif args.cmd == "autostart":
        autostart()
    elif args.cmd == "watch":
        try:
            watch(load_config(), load_state(), args.include_existing)
        except KeyboardInterrupt:
            log("종료합니다.")
    elif args.cmd == "flush":
        FLUSH.touch()
        print("run.bat 이 켜져 있으면 곧 지금까지 모인 킬로 쇼츠를 만듭니다.")
    else:
        test(args.files, load_config())


if __name__ == "__main__":
    main()
