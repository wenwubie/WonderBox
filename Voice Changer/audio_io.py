"""变声器的音频 I/O 与重采样（真机零新增 Python 依赖）。

真机走 ALSA 自带的 arecord / aplay 子进程 + 管道：
  - 录音必须显式 plughw（/etc/asound.conf 的 default 是 dmix 播放，不支持 capture）
  - 播放走 default（dmix），可与启动器常驻的静音播放流共享，避免 device busy
  - 内部 DSP 固定 16 kHz 单声道，48 kHz <-> 16 kHz 用 3:1 多相 FIR 抽取/插值
  - 实测 voiceHAT 麦克风拾音电平很低且带直流偏置：取有效声道、~80 Hz 高通去直流，
    再乘 VOICE_INPUT_GAIN（默认 32）才能越过 DSP 噪声门（详见 README 第 8 节）

电脑模拟环境没有 I2S 声卡，默认用 PygameSpeakerStream：把一段项目自带的
真实中文朗读（assets/demo_voice.ogg）当"虚拟麦克风"**循环读出**喂给 DSP，
变声后由 pygame 送到电脑扬声器发声（零新增依赖，按 K3 即可听到萝莉/女声
等音色）。注意：模拟默认**不是**从电脑 MIC 取声，输入是固定的示例人声，
听起来像自动循环播放一段音效；只有真机 ALSA 或下面的 sounddevice 才是实时
采集。装了 sounddevice 且设 VOICE_USE_MIC=1 时可改用真实麦克风；音源缺失
时才回退正弦伪语音；连 pygame 音频都不可用时降级到 DemoStream（只驱动 UI）。
"""
import math
import os
import select
import subprocess
import sys
import time

import numpy as np

from dsp import RATE, HOP

_TWO_PI = 2.0 * np.pi

HW_RATE = 48000
HW_CHANNELS = 2
DECIM = HW_RATE // RATE                 # 3
BLOCK_HW = HOP * DECIM                 # 192 帧 @48k = 4 ms
CAPTURE_BYTES = BLOCK_HW * HW_CHANNELS * 4   # S32_LE 双声道

CAPTURE_DEVICE = os.environ.get("VOICE_CAPTURE_DEVICE", "plughw:sndrpigooglevoi,0")
PLAYBACK_DEVICE = os.environ.get("VOICE_PLAYBACK_DEVICE", "default")
LOW_LATENCY = os.environ.get("VOICE_LOW_LATENCY", "") == "1"
# Google voiceHAT 的 ICS-43434 实测拾音电平很低（满幅喇叭自环仅约 -61 dBFS），
# 必须做输入增益才能越过 DSP 噪声门；可用 VOICE_INPUT_GAIN 现场微调。
INPUT_GAIN = float(os.environ.get("VOICE_INPUT_GAIN", "32"))
_HP_ALPHA = math.exp(-2.0 * math.pi * 80.0 / RATE)   # ~80 Hz 一阶高通去直流

_FIR_TAPS = 31
_MID = _FIR_TAPS // 2
_index = np.arange(_FIR_TAPS) - _MID
# 截止 1/(2*DECIM) = 1/6 相对采样率，Hamming 加窗，去直流增益=1
_FIR = np.sinc(_index / float(DECIM)) * np.hamming(_FIR_TAPS)
_FIR = (_FIR / _FIR.sum()).astype(np.float32)


def _make_fir():
    """返回卷积状态数组（与 _FIR 配套）。"""
    return np.zeros(_FIR_TAPS - 1, dtype=np.float32)


def downsample(block, state):
    """48k 单声道 -> 16k 单声道；返回 (结果, 新状态)。"""
    padded = np.concatenate((state, block))
    filtered = np.convolve(padded, _FIR, mode="valid")
    new_state = padded[-(_FIR_TAPS - 1):].copy()
    return filtered[::DECIM].astype(np.float32), new_state


def upsample(block, state):
    """16k 单声道 -> 48k 单声道；返回 (结果, 新状态)。"""
    up = np.zeros(block.size * DECIM, dtype=np.float32)
    up[::DECIM] = block
    padded = np.concatenate((state, up))
    filtered = np.convolve(padded, _FIR, mode="valid") * DECIM
    new_state = padded[-(_FIR_TAPS - 1):].copy()
    return filtered.astype(np.float32), new_state


class StreamError(RuntimeError):
    pass


class AudioStream:
    """统一接口：start / read() -> 16k float32 块 / write(16k float32) / stop / status。"""

    name = "base"
    note = ""

    def start(self):
        raise NotImplementedError

    def ready(self):
        """是否有数据可读；默认 True（演示/本机后端自有节流）。"""
        return True

    def blocks_needed(self):
        """本帧应处理的音频块数；None = 主循环用默认 BLOCKS_PER_FRAME。

        按墙钟驱动播放的后端（PygameSpeakerStream）覆盖此方法，让产出
        速率追平真实播放速率，避免供给慢于播放而断续。
        """
        return None

    def read(self):
        raise NotImplementedError

    def write(self, block):
        raise NotImplementedError

    def stop(self):
        pass

    @property
    def status(self):
        return ""


class AlsaPipeStream(AudioStream):
    """真机：arecord / aplay 管道全双工。"""

    name = "alsa"

    def __init__(self, capture=CAPTURE_DEVICE, playback=PLAYBACK_DEVICE,
                 low_latency=LOW_LATENCY):
        self.capture_device = capture
        self.playback_device = playback if not low_latency else capture
        self.low_latency = low_latency
        self.rec = None
        self.play = None
        self.down_state = _make_fir()
        self.up_state = _make_fir()
        self.hp_x = np.zeros(HOP, dtype=np.float32)
        self.hp_y = np.zeros(HOP, dtype=np.float32)
        self.cap_buffer = bytearray()
        self._anchor = 0.0
        self._produced = 0
        self._error = ""
        self.note = "I2S 麦克风 → 喇叭"
        self.MAX_BLOCKS_PER_FRAME = 24   # 96 ms 追平上限，防止卡顿时长时间阻塞 UI

    def start(self):
        rec_cmd = ["arecord", "-D", self.capture_device, "-f", "S32_LE",
                   "-r", str(HW_RATE), "-c", str(HW_CHANNELS), "-t", "raw", "-", "-q"]
        play_cmd = ["aplay", "-D", self.playback_device,
                    "-f", "S16_LE", "-r", str(HW_RATE), "-c", str(HW_CHANNELS),
                    "-t", "raw", "-", "-q"]
        if self.low_latency:
            rec_cmd += ["--period-size", "256", "--buffer-size", "1024"]
            play_cmd += ["--period-size", "256", "--buffer-size", "1024"]
        try:
            self.rec = subprocess.Popen(rec_cmd, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, bufsize=0)
            self.play = subprocess.Popen(play_cmd, stdin=subprocess.PIPE,
                                         stderr=subprocess.DEVNULL, bufsize=0)
        except (OSError, ValueError) as exc:
            self.stop()
            raise StreamError("无法启动 arecord/aplay：%s" % exc) from exc
        self._anchor = time.monotonic()
        self._produced = 0
        return self

    def blocks_needed(self):
        """按墙钟追平 16 kHz 实时速率。

        主循环限定 30 fps（约 33 ms/帧），而每块只有 4 ms；若沿用默认
        BLOCKS_PER_FRAME=2，则每帧只采/放 8 ms，实际只有约 1/4 实时速度，
        声音会变成断续慢放甚至听不见。这里按经过的墙钟给出本帧应处理块数。
        """
        elapsed = time.monotonic() - self._anchor
        target = elapsed * RATE / float(HOP)
        need = int(target + 2 - self._produced)
        return max(1, min(need, self.MAX_BLOCKS_PER_FRAME))

    def ready(self):
        if len(self.cap_buffer) >= CAPTURE_BYTES:
            return True
        if self.rec is None or self.rec.stdout is None:
            return False
        try:
            readable, _, _ = select.select([self.rec.stdout], [], [], 0)
            return bool(readable)
        except (OSError, ValueError):
            return True

    def read(self):
        if self.rec is None or self.rec.poll() is not None:
            raise StreamError("录音进程已退出（检查 VOICE_CAPTURE_DEVICE 与 arecord -l）")
        self._produced += 1
        # 管道是流式的，一次 read 可能不足一整块；累积到 CAPTURE_BYTES 再解码
        while len(self.cap_buffer) < CAPTURE_BYTES:
            chunk = os.read(self.rec.stdout.fileno(), CAPTURE_BYTES - len(self.cap_buffer))
            if not chunk:
                raise StreamError("麦克风读数据失败")
            self.cap_buffer.extend(chunk)
        data = bytes(self.cap_buffer[:CAPTURE_BYTES])
        del self.cap_buffer[:CAPTURE_BYTES]
        raw = np.frombuffer(data, dtype="<i4").reshape(-1, HW_CHANNELS)
        # ICS-43434 的 24 bit 数据在 32 bit 容器里左对齐；实测只有一路接了
        # 麦克风、另一路恒为 0，直接 mean() 会把有效信号减半（损失 6 dB）。
        scale = 1.0 / float(1 << 31)
        mono = raw[:, 0].astype(np.float32) * scale
        if HW_CHANNELS > 1 and np.any(raw[:, 1] != 0):
            mono = (mono + raw[:, 1].astype(np.float32) * scale) * 0.5
        out, self.down_state = downsample(mono, self.down_state)
        # 一阶高通去直流（~80 Hz @16 kHz）：麦克风直流偏置约 0.0019，
        # 不去掉会被输入增益放大，抬高底噪并可能误开噪声门。
        hp = _HP_ALPHA * (self.hp_y + out - self.hp_x)
        self.hp_x = out
        self.hp_y = hp
        return (hp * INPUT_GAIN).astype(np.float32)

    def write(self, block):
        if self.play is None or self.play.poll() is not None:
            raise StreamError("放音进程已退出（检查 VOICE_PLAYBACK_DEVICE 与 aplay -l）")
        hw, self.up_state = upsample(np.asarray(block, dtype=np.float32), self.up_state)
        pcm = np.clip(hw * 32767.0, -32768, 32767).astype("<i2")
        stereo = np.repeat(pcm[:, None], HW_CHANNELS, axis=1).ravel()
        try:
            self.play.stdin.write(stereo.tobytes())
        except (BrokenPipeError, OSError) as exc:
            raise StreamError("喇叭写数据失败：%s" % exc) from exc

    def stop(self):
        for proc in (self.play, self.rec):
            if proc is None:
                continue
            try:
                if proc.stdin:
                    proc.stdin.close()
                proc.terminate()
                proc.wait(timeout=1.0)
            except (OSError, ValueError, subprocess.TimeoutExpired):
                try:
                    proc.kill()
                    proc.wait(timeout=0.5)
                except (OSError, subprocess.TimeoutExpired):
                    pass
        self.rec = self.play = None

    @property
    def status(self):
        return self._error


class DemoStream(AudioStream):
    """模拟环境：内置伪语音（谐波 + 共振峰 + 音节包络）驱动完整链路。"""

    name = "demo"
    note = "演示模式：本机无 I2S 麦克风"

    def __init__(self):
        self.t = 0.0
        self.rng = np.random.default_rng(7)

    def read(self):
        n = HOP
        t = self.t + np.arange(n) / float(RATE)
        self.t += n / float(RATE)
        # 基频缓慢起伏 + 音节包络，听起来像有节奏的"说话"
        f0 = 150.0 + 22.0 * np.sin(_TWO_PI * 0.7 * t)
        syllable = 0.35 + 0.65 * (0.5 + 0.5 * np.sin(_TWO_PI * 2.3 * t)) ** 2
        wave = np.zeros(n, dtype=np.float32)
        for harmonic, gain in ((1, 1.0), (2, 0.55), (3, 0.3), (4, 0.16), (5, 0.08)):
            wave += gain * np.sin(_TWO_PI * harmonic * f0 * t)
        wave = wave * syllable * 0.12
        wave += (self.rng.standard_normal(n) * 0.001).astype(np.float32)
        return wave.astype(np.float32)

    def write(self, block):
        pass


class PygameSpeakerStream(AudioStream):
    """模拟环境默认后端：示例人声 → DSP 变声 → pygame 电脑扬声器真实出声。

    零新增依赖：SDL 用系统声卡，pygame.mixer.Channel.queue() 无缝续播。
    read() 用一段**真实中文朗读 TTS**（assets/demo_voice.ogg）当"虚拟麦克风
    输入"，按 HOP 块循环喂出，write() 把变声结果真正播放——因此电脑上按 K3
    启动听到的是可辨识的人声变成萝莉/女声/大叔等音色，而不是合成电子音。
    音源加载失败才回退到内置正弦伪语音（仅保证链路可用）。

    blocks_needed() 按墙钟追平产出速率，保证供给不慢于 16000 Hz 播放而断续。
    """

    name = "pygame"
    note = "模拟：示例人声 → 电脑扬声器"
    BUFFER_BLOCKS = 8          # 每个 Sound 32ms（8 × 4ms 块）
    MAX_BLOCKS_PER_FRAME = 48  # 卡顿时一次最多补这么多块，防止长阻塞
    VOICE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              "assets", "demo_voice.ogg")

    def __init__(self):
        self.t = 0.0
        self.rng = np.random.default_rng(7)
        self.pending = []
        self.channel = None
        self.channels = 1
        self._anchor = 0.0
        self._produced = 0.0
        self._voice = None
        self._cursor = 0

    def start(self):
        import pygame
        info = pygame.mixer.get_init()
        if info is None:
            pygame.mixer.init(frequency=RATE, size=-16, channels=2)
            info = pygame.mixer.get_init()
        if info is None:
            raise StreamError("pygame 音频不可用")
        if abs(info[0] - RATE) > 1:
            raise StreamError("pygame 音频频率 %d 与 DSP %d 不符" % (info[0], RATE))
        self.channels = info[2]
        self.channel = pygame.mixer.Channel(0)
        self._anchor = time.monotonic()
        self._produced = 0.0
        self._voice = self._load_voice()
        self._cursor = 0
        return self

    def _load_voice(self):
        """把示例人声 ogg 解码成 16k 单声道 float32；SDL_mixer 会按当前
        mixer 频率（已 pre_init 为 RATE）自动重采样，无需自己写重采样。

        首尾各做 8ms 线性淡化，循环接缝处两边幅度都接近 0，避免爆音。
        任何失败返回 None，由 read() 回退到正弦伪语音。
        """
        import pygame
        try:
            import pygame.sndarray as sa
            snd = pygame.mixer.Sound(file=self.VOICE_FILE)
            arr = sa.array(snd)
            mono = arr.astype(np.float32).mean(axis=1) / 32768.0
            fade = int(0.008 * RATE)
            if mono.size > 2 * fade:
                mono[:fade] *= np.linspace(0.0, 1.0, fade, dtype=np.float32)
                mono[-fade:] *= np.linspace(1.0, 0.0, fade, dtype=np.float32)
            peak = float(np.max(np.abs(mono)))
            if peak > 0:
                mono *= 0.6 / peak
            return mono if mono.size >= HOP else None
        except Exception:
            return None

    def blocks_needed(self):
        elapsed = time.monotonic() - self._anchor
        target = elapsed * RATE / float(HOP)
        # +4 块预滚余量，让 Channel 始终有一点积压、queue 不空
        need = int(target + 4 - self._produced)
        return max(0, min(need, self.MAX_BLOCKS_PER_FRAME))

    def read(self):
        self._produced += 1
        if self._voice is not None:
            n = HOP
            end = self._cursor + n
            if end <= self._voice.size:
                out = self._voice[self._cursor:end]
                self._cursor = end
            else:
                # 跨循环接缝拼接；首尾已淡化，接缝处幅度接近 0，无爆音
                first = self._voice[self._cursor:]
                self._cursor = n - first.size
                out = np.concatenate((first, self._voice[:self._cursor]))
            return np.ascontiguousarray(out, dtype=np.float32)
        return self._synth_fallback()

    def _synth_fallback(self):
        """音源缺失时的兜底：正弦伪语音（非人声，仅保证链路可用）。"""
        n = HOP
        t = self.t + np.arange(n) / float(RATE)
        self.t += n / float(RATE)
        f0 = 150.0 + 22.0 * np.sin(_TWO_PI * 0.7 * t)
        syllable = 0.35 + 0.65 * (0.5 + 0.5 * np.sin(_TWO_PI * 2.3 * t)) ** 2
        wave = np.zeros(n, dtype=np.float32)
        for harmonic, gain in ((1, 1.0), (2, 0.55), (3, 0.3), (4, 0.16), (5, 0.08)):
            wave += gain * np.sin(_TWO_PI * harmonic * f0 * t)
        wave = wave * syllable * 0.12
        wave += (self.rng.standard_normal(n) * 0.001).astype(np.float32)
        return wave.astype(np.float32)

    def write(self, block):
        import pygame
        self.pending.append(np.asarray(block, dtype=np.float32))
        if len(self.pending) < self.BUFFER_BLOCKS:
            return
        buf = np.concatenate(self.pending)
        self.pending = []
        pcm = np.clip(buf * 32767.0, -32768, 32767).astype("<i2")
        if self.channels >= 2:
            pcm = np.repeat(pcm[:, None], self.channels, axis=1).ravel()
        snd = pygame.mixer.Sound(buffer=pcm.tobytes())
        # Channel.queue() 让当前 Sound 播完无缝接下一个，避免小块调度断续
        if self.channel.get_busy():
            if self.channel.get_queue() is None:
                self.channel.queue(snd)
        else:
            self.channel.play(snd)

    def stop(self):
        if self.channel is not None:
            try:
                self.channel.stop()
            except Exception:
                pass
            self.channel = None
        self.pending = []
        self._voice = None
        self._cursor = 0


class SoundDeviceStream(AudioStream):
    """可选：电脑装了 sounddevice 时用真实麦克风/喇叭。"""

    name = "sounddevice"
    note = "本机麦克风"

    def __init__(self):
        import sounddevice as sd
        self.sd = sd
        self.in_stream = sd.InputStream(samplerate=HW_RATE, channels=1,
                                        dtype="float32", blocksize=BLOCK_HW)
        self.out_stream = sd.OutputStream(samplerate=HW_RATE, channels=1,
                                         dtype="float32", blocksize=BLOCK_HW)
        self.down_state = _make_fir()
        self.up_state = _make_fir()

    def start(self):
        self.in_stream.start()
        self.out_stream.start()
        return self

    def read(self):
        data, _ = self.in_stream.read(BLOCK_HW)
        out, self.down_state = downsample(data.ravel(), self.down_state)
        return out

    def write(self, block):
        hw, self.up_state = upsample(np.asarray(block, dtype=np.float32), self.up_state)
        self.out_stream.write(hw.reshape(-1, 1))

    def stop(self):
        for stream in (self.in_stream, self.out_stream):
            try:
                stream.stop()
                stream.close()
            except Exception:
                pass


def open_stream(simulate):
    """按环境选后端；真机失败时抛 StreamError 由 UI 显示。"""
    if simulate:
        # 显式要求真实麦克风（需 pip install sounddevice）
        if os.environ.get("VOICE_USE_MIC", "") == "1":
            try:
                return SoundDeviceStream().start()
            except Exception as exc:
                raise StreamError(
                    "真实麦克风不可用（需 pip install sounddevice）：%s" % exc) from exc
        # 默认：虚拟语音 + pygame 电脑扬声器，开箱即听
        try:
            return PygameSpeakerStream().start()
        except Exception:
            return DemoStream()   # 连 pygame 音频都不可用 → 只驱动 UI 电平
    return AlsaPipeStream().start()
