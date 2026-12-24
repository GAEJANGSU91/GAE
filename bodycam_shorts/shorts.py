"""Bodycam 녹화 -> KILL 표시와 내 사격 확인 -> 세로 쇼츠 변환 -> YouTube 업로드."""
import argparse
import datetime as dt
import json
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
CLIENT_SECRET, TOKEN = BASE / "client_secret.json", BASE / "token.json"
KILL_LOG = BASE / "kills.log"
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
    if cfg["layout"] not in ("full", "blur"):
        sys.exit('config.json 의 layout 은 "full" 또는 "blur" 여야 합니다.')
    if not cfg["titles"]:
        sys.exit("config.json 의 titles 에 제목을 하나 이상 넣어주세요.")
    return cfg


def load_state():
    if STATE.exists():
        return json.loads(STATE.read_text("utf-8"))
    return {"baseline_dir": None, "sources": {}, "counter": 0}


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


def group_kills(kills, max_len, before, after):
    """가까운 킬은 한 쇼츠로 묶는다. kills 는 킬마다 (첫 발사, 마지막 발사)."""
    groups = []
    for first, last in sorted(set(kills)):
        if groups and last + after - (groups[-1][0][0] - before) <= max_len:
            groups[-1].append((first, last))
        else:
            groups.append([(first, last)])
    return groups


def pick_clips(path, cfg):
    """쇼츠로 만들 구간 [{start, length, kills}] (kills 는 클립 안에서의 킬 시각)."""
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

    before, after = cfg["seconds_before"], cfg["seconds_after"]
    clips = []
    for group in group_kills(kills, cfg["max_clip_seconds"], before, after):
        first, last = group[0][0], group[-1][1]
        start, end = max(0.0, first - before), min(duration, last + after)
        for t in camera_off_times(path, start, end - start):
            if t < first:
                start = max(start, t + 0.3)
            elif t > last:
                end = min(end, max(t - 0.2, last + 0.5))
        clips.append({"start": round(start, 2), "length": round(end - start, 2),
                      "kills": [round(k[1] - start, 2) for k in group]})
    return clips


# ---------- 세로 영상 ----------

def render(src, clip, dst, cfg):
    dst.parent.mkdir(exist_ok=True)
    # 구석의 성능 표시와 KILL 상자는 잘려 나간다
    look = f"crop=iw:ih*0.975:0:ih*0.025,eq=gamma={float(cfg['brightness'])}"
    if cfg["layout"] == "full":
        video = (f"[0:v:0]{look},scale=1080:1920:force_original_aspect_ratio=increase,"
                 "crop=1080:1920,setsar=1[base];")
    else:
        video = (f"[0:v:0]{look},split[a][b];"
                 "[a]scale=270:480:force_original_aspect_ratio=increase,crop=270:480,"
                 "boxblur=12:2,eq=brightness=-0.1,scale=1080:1920,setsar=1[bg];"
                 "[b]crop=iw/1.4:ih,scale=1080:1920:force_original_aspect_ratio=decrease,setsar=1[fg];"
                 "[bg][fg]overlay=(W-w)/2:(H-h)/2[base];")
    cmd = [ffmpeg(), "-v", "error", "-nostdin", "-y", "-ss", str(clip["start"]), "-t", str(clip["length"]),
           "-i", str(src)]
    if cfg["kill_caption"]:
        cmd += ["-loop", "1", "-framerate", "60", "-t", str(clip["length"]), "-i", str(BASE / "kill.png")]
        shown = "+".join(f"between(t,{k},{k + 1.8:.2f})" for k in clip["kills"])
        pop = "+".join(f"between(t,{k},{k + 0.15:.2f})*({k + 0.15:.2f}-t)*4" for k in clip["kills"])
        video += (f"[1:v]scale=w='trunc(iw*(1+{pop})/2)*2':h=-2:eval=frame[cap];"
                  f"[base][cap]overlay=x=(W-w)/2:y=330-h/2:enable='{shown}',format=yuv420p[v]")
    else:
        video += "[base]format=yuv420p[v]"
    tmp = dst.with_suffix(".part.mp4")
    cmd += ["-filter_complex", video, "-map", "[v]", "-map", "0:a:0?",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-fpsmax", "60",
            "-af", "loudnorm=I=-14:TP=-1.5", "-ar", "48000", "-c:a", "aac", "-b:a", "192k",
            "-t", str(clip["length"]), "-movflags", "+faststart", str(tmp)]
    done = subprocess.run(cmd, capture_output=True)
    if done.returncode:
        raise RuntimeError("변환 실패: " + done.stderr.decode("utf-8", "replace")[-500:])
    os.replace(tmp, dst)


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


def make_metadata(cfg, n, recorded):
    title = cfg["titles"][n % len(cfg["titles"])]
    title = title.replace("{date}", recorded).replace("{n}", str(n))
    title = title.replace("<", "").replace(">", "")[:100]
    return {
        "snippet": {"title": title, "description": cfg["description"],
                    "tags": cfg["tags"], "categoryId": "20"},  # 20 = 게임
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
                entry["clips"].append({**clip, "n": n, "recorded": recorded,
                                       "file": str(OUTPUT / f"bodycam_{recorded}_{n:04d}.mp4"),
                                       "status": "planned", "attempts": 0})
            save_state(state)
        for clip in entry["clips"]:
            if clip["status"] == "planned":
                render(path, clip, Path(clip["file"]), cfg)
                clip["status"] = "rendered"
                save_state(state)
                log(f"  쇼츠 완성: {clip['file']} ({clip['length']:.0f}초)")
        entry["status"] = "done"
    except (RuntimeError, OSError) as e:
        entry["attempts"] += 1
        if entry["attempts"] >= MAX_ATTEMPTS:
            entry["status"] = "failed"
        log(f"  오류({entry['attempts']}/{MAX_ATTEMPTS}): {e}")
    save_state(state)
    return entry


def upload_pending(cfg, state):
    """대기 중인 쇼츠를 하루 한도 안에서 업로드. 보류 사유가 있으면 문자열로 반환."""
    clips = [c for e in state["sources"].values() for c in e["clips"]]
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
                result = upload(service, path, make_metadata(cfg, clip["n"], clip["recorded"]))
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
    retry_at, last_reason = 0, None
    while True:
        try:
            for p in list_videos(folder):
                known = state["sources"].get(source_key(p))
                if (known is None or known["status"] == "new") and is_finished(p):
                    process_source(p, cfg, state)
        except OSError as e:  # 스캔 도중 파일이 지워지거나 드라이브가 빠진 경우
            log(f"폴더를 읽는 중 오류, 다시 시도합니다: {e}")
        if cfg["upload"] and time.time() >= retry_at:
            reason = upload_pending(cfg, state)
            if reason:
                retry_at = time.time() + 600
                if reason != last_reason:
                    log(f"{reason} (10분마다 다시 시도)")
            last_reason = reason
        time.sleep(POLL_SECONDS)


def setup():
    cfg = load_config()
    videos = Path.home() / "Videos"
    guess = cfg["watch_dir"] or str(next((p for p in (videos / "Bodycam", videos / "BODYCAM") if p.is_dir()), ""))
    print("Bodycam 녹화가 저장되는 폴더를 입력하세요. 이 폴더의 새 영상이 모두 쇼츠 대상이 됩니다.")
    print("다른 게임이나 개인 영상이 섞이지 않는 전용 폴더여야 합니다.")
    answer = input(f"폴더 [{guess}]: ").strip().strip('"') or guess
    if not answer or not Path(answer).is_dir():
        sys.exit(f"폴더를 찾을 수 없습니다: {answer}")
    cfg["watch_dir"] = str(Path(answer).resolve())
    CONFIG.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), "utf-8")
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
    t = sub.add_parser("test", help="업로드 없이 영상 하나를 쇼츠로 변환")
    t.add_argument("file", type=Path)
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
    else:
        cfg = load_config()
        for i, clip in enumerate(pick_clips(args.file, cfg), 1):
            dst = OUTPUT / f"test_{args.file.stem}_{i}.mp4"
            render(args.file, clip, dst, cfg)
            log(f"  {clip['start']:.0f}초부터 {clip['length']:.0f}초: {dst}")


if __name__ == "__main__":
    main()
