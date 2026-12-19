"""ffprobe + ffmpeg pipe.

Логика:
1. probe() читает кодек видео и список аудиодорожек.
2. make_session() решает direct / audio-only / transcode, оценивает суммарный битрейт
   и длительность — этого хватает, чтобы Chromecast мог делать seek.
3. open_stream() стартует ffmpeg-процесс, выдающий fragmented MP4 в stdout.
   Стартовая позиция каста вшивается в поток (ffmpeg -ss): Chromecast игнорирует
   currentTime в LOAD, т.к. у fMP4 без длительности он не знает, куда сикаться.
   При seek (Range-запрос с не-нулевого байта) ffmpeg рестартуется с -ss <время>.
   Маппинг байт↔время — через средний битрейт, это приближение, но достаточное.

Один ffmpeg на сессию. Сессии живут в реестре в main.py; здесь только примитивы.
"""
from __future__ import annotations

import json
import logging
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator, Optional

# На Windows прячем консольное окно дочернего процесса. На прочих ОС — 0.
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0

from config import Config

logger = logging.getLogger(__name__)

# Кодеки видео, которые Chromecast играет нативно (без транскода).
DIRECT_VIDEO_CODECS = {"h264"}

# Аудиокодеки, которые Chromecast играет нативно.
DIRECT_AUDIO_CODECS = {"aac", "mp3", "ac3", "eac3"}

OUTPUT_MIME = "video/mp4"

# Дефолтный целевой битрейт для транскода (бит/с). 6 Mbps хватает для 1080p H.264.
TRANSCODE_VIDEO_BITRATE = 6_000_000

# Битрейт AAC при перекодировании аудио (бит/с).
TRANSCODE_AUDIO_BITRATE = 192_000


@dataclass
class AudioTrack:
    index: int               # абсолютный stream index в файле (ffmpeg -map 0:<index>)
    audio_index: int         # порядковый номер среди аудио (0,1,2...) — для UI
    codec: str
    lang: Optional[str]
    title: Optional[str]
    channels: Optional[int]


@dataclass
class ProbeResult:
    duration: float
    video_codec: str
    width: Optional[int]
    height: Optional[int]
    audio_tracks: list[AudioTrack]
    container_bitrate: Optional[int]  # бит/с, если ffprobe смог посчитать


@dataclass
class StreamSession:
    token: str
    path: Path
    rel_path: str             # путь, как пришёл от фронта (для positions / recents)
    audio_track: AudioTrack
    video_codec: str
    duration: float
    mode: str                 # 'direct' | 'audio-transcode' | 'video-transcode'
    estimated_bitrate: int    # бит/с — для seek-маппинга
    title: str
    # Позиция фильма, с которой начинается поток (байт 0 = это время).
    # Chromecast игнорирует currentTime в LOAD для потока без длительности
    # (fMP4 empty_moov), поэтому стартовую позицию вшиваем в сам поток через -ss.
    start_seconds: float = 0.0
    process: Optional[subprocess.Popen] = field(default=None, repr=False)

    @property
    def estimated_size(self) -> int:
        # Размер «хвоста» фильма от start_seconds — это то, что реально
        # выдаёт ffmpeg, и это же total для Content-Range.
        return int(self.estimated_bitrate * max(0.0, self.duration - self.start_seconds) / 8)


class Streamer:
    def __init__(self, config: Config) -> None:
        self.config = config

    # --- probe ---------------------------------------------------------------

    def probe(self, path: Path) -> ProbeResult:
        cmd = [
            str(self.config.ffprobe_path),
            "-v", "error",
            "-print_format", "json",
            "-show_format",
            "-show_streams",
            str(path),
        ]
        logger.debug("ffprobe: %s", cmd)
        result = subprocess.run(cmd, capture_output=True, check=True, creationflags=_NO_WINDOW)
        data = json.loads(result.stdout.decode("utf-8", errors="replace"))

        duration = float(data.get("format", {}).get("duration", 0) or 0)
        container_bitrate_raw = data.get("format", {}).get("bit_rate")
        container_bitrate = int(container_bitrate_raw) if container_bitrate_raw else None

        video_codec = ""
        width: Optional[int] = None
        height: Optional[int] = None
        audio_tracks: list[AudioTrack] = []
        audio_counter = 0

        for stream in data.get("streams", []):
            ctype = stream.get("codec_type")
            if ctype == "video" and not video_codec:
                video_codec = (stream.get("codec_name") or "").lower()
                width = stream.get("width") or None
                height = stream.get("height") or None
            elif ctype == "audio":
                tags = stream.get("tags", {}) or {}
                audio_tracks.append(
                    AudioTrack(
                        index=stream["index"],
                        audio_index=audio_counter,
                        codec=(stream.get("codec_name") or "").lower(),
                        lang=tags.get("language"),
                        title=tags.get("title"),
                        channels=stream.get("channels"),
                    )
                )
                audio_counter += 1

        return ProbeResult(
            duration=duration,
            video_codec=video_codec,
            width=width,
            height=height,
            audio_tracks=audio_tracks,
            container_bitrate=container_bitrate,
        )

    # --- session -------------------------------------------------------------

    def keyframe_before(self, path: Path, target: float, window: float = 15.0) -> Optional[float]:
        """Время ключевого кадра видеодорожки, ближайшего к target снизу.
        Нужен, чтобы стартовать ffmpeg ровно с ключевого кадра: иначе при
        -c:v copy ffmpeg сам снапится назад (до ~GOP), аудио стартует с target,
        и между дорожками образуется дырка в несколько секунд — mp4-муксер
        выражает её пустым edit'ом в elst, на котором у Chromecast ломается
        таймлайн (currentTime застревает в 0). None — не удалось узнать."""
        interval = f"{max(0.0, target - window):.3f}%{target:.3f}"
        cmd = [
            str(self.config.ffprobe_path),
            "-v", "error",
            "-select_streams", "v:0",
            "-show_entries", "packet=pts_time,flags",
            "-of", "json",
            "-read_intervals", interval,
            str(path),
        ]
        try:
            result = subprocess.run(
                cmd, capture_output=True, check=True,
                creationflags=_NO_WINDOW, timeout=15,
            )
            data = json.loads(result.stdout.decode("utf-8", errors="replace"))
        except Exception:
            logger.exception("keyframe_before: ffprobe не смог прочитать %s", path)
            return None
        last_kf: Optional[float] = None
        for pkt in data.get("packets", []):
            pts_raw = pkt.get("pts_time")
            if pts_raw is None or "K" not in (pkt.get("flags") or ""):
                continue
            pts = float(pts_raw)
            if pts <= target:
                last_kf = pts
        return last_kf

    def make_session(
        self,
        token: str,
        path: Path,
        audio_index: int,
        rel_path: str,
        probe: Optional[ProbeResult] = None,
        start_seconds: float = 0.0,
    ) -> StreamSession:
        probe = probe or self.probe(path)
        if not probe.audio_tracks:
            raise ValueError(f"В файле нет аудиодорожек: {path}")
        if audio_index < 0 or audio_index >= len(probe.audio_tracks):
            raise ValueError(f"audio_index {audio_index} вне диапазона")
        track = probe.audio_tracks[audio_index]

        video_ok = probe.video_codec in DIRECT_VIDEO_CODECS
        audio_ok = track.codec in DIRECT_AUDIO_CODECS

        if video_ok and audio_ok:
            mode = "direct"
        elif video_ok and not audio_ok:
            mode = "audio-transcode"
        else:
            mode = "video-transcode"

        if mode == "video-transcode":
            estimated = TRANSCODE_VIDEO_BITRATE + TRANSCODE_AUDIO_BITRATE
        elif mode == "audio-transcode":
            video_br = probe.container_bitrate or 6_000_000
            estimated = video_br + TRANSCODE_AUDIO_BITRATE
        else:
            estimated = probe.container_bitrate or 6_000_000

        # Стартовую позицию вшиваем в поток (см. комментарий в StreamSession).
        start_seconds = max(0.0, min(float(start_seconds), max(0.0, probe.duration - 1.0)))
        if start_seconds > 0:
            # Снап к ключевому кадру: и видео, и аудио начнутся с одного места
            # (иначе пустой edit в elst ломает таймлайн Chromecast, а позиция
            # в UI уезжает на размер GOP). keyframe_before вернёт None при
            # сбое — тогда оставляем позицию как есть.
            kf = self.keyframe_before(path, start_seconds)
            if kf is not None and kf > 0:
                start_seconds = kf

        return StreamSession(
            token=token,
            path=path,
            rel_path=rel_path,
            audio_track=track,
            video_codec=probe.video_codec,
            duration=probe.duration,
            mode=mode,
            estimated_bitrate=estimated,
            title=path.stem,
            start_seconds=start_seconds,
        )

    # --- ffmpeg --------------------------------------------------------------

    # Ключевой кадр — не ровно цель: при -ss точно по ключевому кадру ffmpeg
    # отбрасывает аудио до следующего GOP (дырка ~GOP в начале потока).
    # Небольшой сдвиг вперёд оставляет аудио у цели (дырка ~0.3с).
    SEEK_EPSILON = 0.25

    def _build_cmd(self, session: StreamSession, start_seconds: float) -> list[str]:
        cmd: list[str] = [str(self.config.ffmpeg_path), "-loglevel", "error", "-nostdin"]
        if start_seconds > 0:
            # -ss перед -i — быстрый seek по ключевым кадрам.
            cmd += ["-ss", f"{start_seconds + self.SEEK_EPSILON:.3f}"]
        cmd += ["-i", str(session.path)]

        cmd += ["-map", "0:v:0", "-map", f"0:{session.audio_track.index}", "-sn"]

        if session.mode == "direct":
            cmd += ["-c:v", "copy", "-c:a", "copy"]
        elif session.mode == "audio-transcode":
            cmd += [
                "-c:v", "copy",
                "-c:a", "aac", "-b:a", str(TRANSCODE_AUDIO_BITRATE), "-ac", "2",
            ]
        else:  # video-transcode
            cmd += [
                "-c:v", self.config.hevc_encoder,
                "-preset", "fast",
                "-b:v", str(TRANSCODE_VIDEO_BITRATE),
                "-maxrate", str(TRANSCODE_VIDEO_BITRATE),
                "-bufsize", str(TRANSCODE_VIDEO_BITRATE * 2),
                "-pix_fmt", "yuv420p",
            ]
            if session.audio_track.codec in DIRECT_AUDIO_CODECS:
                cmd += ["-c:a", "copy"]
            else:
                cmd += [
                    "-c:a", "aac", "-b:a", str(TRANSCODE_AUDIO_BITRATE), "-ac", "2",
                ]

        # Fragmented MP4 для стриминга через pipe.
        # avoid_negative_ts: при старте с -ss таймстампы могут стать
        # отрицательными — demuxer Chromecast на этом падает (сессия ERROR).
        # use_editlist 0: времена несут tfdt фрагментов; edit list'ы (в т.ч.
        # пустые edit'ы на стыке дорожек) Chromecast разбирает криво —
        # currentTime застревает в нуле.
        # frag_duration 1s вместо frag_keyframe: фрагментация по ключевым
        # кадрам держит первый аудиофрагмент открытым до конца GOP — при
        # высоком битрейте это десятки МБ, дальше буфера Chromecast, и
        # воспроизведение с -ss навсегда виснет в BUFFERING.
        cmd += [
            "-avoid_negative_ts", "make_zero",
            "-use_editlist", "0",
            "-movflags", "empty_moov+default_base_moof+delay_moov",
            "-frag_duration", "1000000",
            "-f", "mp4",
            "pipe:1",
        ]
        return cmd

    def byte_to_seconds(self, session: StreamSession, byte_offset: int) -> float:
        """Байт потока → время фильма. Байт 0 потока = session.start_seconds,
        дальше — через средний битрейт (приближение)."""
        if session.estimated_bitrate <= 0:
            return session.start_seconds
        seconds = session.start_seconds + byte_offset * 8 / session.estimated_bitrate
        return max(session.start_seconds, min(seconds, max(0.0, session.duration - 1.0)))

    def open_stream(
        self,
        session: StreamSession,
        start_byte: int = 0,
        chunk_size: int = 64 * 1024,
    ) -> Iterator[bytes]:
        """Стартует ffmpeg и итерирует чанки stdout. Процесс убивается, если генератор закрыт."""
        start_seconds = self.byte_to_seconds(session, start_byte)
        cmd = self._build_cmd(session, start_seconds)
        logger.info("ffmpeg start: token=%s start=%.1fs mode=%s", session.token, start_seconds, session.mode)
        logger.debug("ffmpeg cmd: %s", " ".join(cmd))

        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
            creationflags=_NO_WINDOW,
        )
        session.process = proc

        # Дренируем stderr в фоне в лог, иначе пайп переполнится и ffmpeg повиснет.
        stderr_thread = threading.Thread(
            target=_drain_stderr, args=(proc, session.token), daemon=True
        )
        stderr_thread.start()

        try:
            assert proc.stdout is not None
            while True:
                chunk = proc.stdout.read(chunk_size)
                if not chunk:
                    break
                yield chunk
        finally:
            self._terminate(proc)
            if session.process is proc:
                session.process = None

    @staticmethod
    def _terminate(proc: subprocess.Popen) -> None:
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
            except Exception:
                pass

    @staticmethod
    def terminate_session(session: StreamSession) -> None:
        if session.process is not None:
            Streamer._terminate(session.process)
            session.process = None


def _drain_stderr(proc: subprocess.Popen, token: str) -> None:
    """Читает stderr ffmpeg построчно и пишет в логгер. Работает в daemon-потоке."""
    if proc.stderr is None:
        return
    try:
        for raw in iter(proc.stderr.readline, b""):
            line = raw.decode("utf-8", errors="replace").rstrip()
            if line:
                logger.warning("ffmpeg[%s]: %s", token[:8], line)
    except Exception:
        pass
