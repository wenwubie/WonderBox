"""通用音效输出层：按运行环境自动选择驱动，游戏只管调用 play/start_music。

设计参照 common/spi_lcd.py：

  SIMULATE_AUDIO = None  : 自动。跟随显示环境（有 /dev/fb1 为真机，否则模拟）
  SIMULATE_AUDIO = True  : 强制模拟，用 Windows / PC 系统默认声卡发声
  SIMULATE_AUDIO = False : 强制真机，用树莓派 ALSA（I2S 声卡）

模拟环境下会主动移除 SDL_AUDIODRIVER=dummy，让 pygame 走系统声卡真正发声；
真机环境固定 SDL_AUDIODRIVER=alsa + 48kHz，匹配 googlevoicehat / MAX98357。
音频设备不可用或初始化失败时整体静默降级，游戏逻辑不受影响。

如需强制静音，设环境变量 POKEMON_NO_AUDIO=1（模拟时默认会发声，
即使环境里有测试遗留的 SDL_AUDIODRIVER=dummy 也会被清掉）。
"""
from __future__ import annotations

import io
import os
import re
import wave

from common import sound_settings

# =============================================================================
# 音频目标开关（改这一处即可全项目生效）
#   None  : 自动，跟随 spi_lcd 的模拟/真机判断
#   True  : 强制系统声卡（PC 模拟）
#   False : 强制 ALSA（树莓派真机）
# =============================================================================
SIMULATE_AUDIO = None

# 是否有程序声明需要声音。spi_lcd.init() 据此决定是否跳过 SDL_AUDIODRIVER=dummy。
# 要在 pygame.init()（即 spi_lcd.init()）之前调用 prepare() 才生效。
_ACTIVATED = False


# 淡入毫秒数：消除音效/背景乐起播瞬间的 click 声；0 表示关闭
FADE_IN_MS = 220
MUSIC_FADE_IN_MS = 600

# 支持的文件格式，按优先级排列
SOUND_EXTENSIONS = (".ogg", ".m4a", ".wav", ".mp3")


def _env_flag(name):
    value = os.environ.get(name)
    return value is not None and value.strip().lower() not in ("0", "false", "no", "off", "")


def is_no_audio() -> bool:
    """显式静音开关：POKEMON_NO_AUDIO=1。

    注意：模拟环境里测试脚本常用的 SDL_AUDIODRIVER=dummy 不算静音信号，
    因为 prepare() 会清掉它强制用系统声卡（用户要求模拟时也能发声）。
    """
    return _env_flag("POKEMON_NO_AUDIO")


def want_simulate() -> bool:
    if SIMULATE_AUDIO is not None:
        return bool(SIMULATE_AUDIO)
    from common import spi_lcd
    return spi_lcd.is_simulate()


def is_simulate() -> bool:
    return want_simulate()


def prepare() -> None:
    """声明本程序需要声音，并按环境设置 SDL 音频驱动。

    必须在 pygame.init()（即 spi_lcd.init()）之前调用：
    - 让 spi_lcd 跳过 dummy 音频驱动；
    - 真机固定 ALSA，模拟清掉 dummy 走系统声卡。
    不强制 SDL_AUDIODEV——实测在 googlevoicehat 上直接指定 dmix 会令
    mixer 初始化失败、语音/音效全没。多进程共享改由 Pi 上的
    /etc/asound.conf（tools/asound.conf.dmix：default = plug + dmix）实现。
    """
    global _ACTIVATED
    if is_no_audio():
        # 显式静音：不声明，让 spi_lcd 继续用 dummy，彻底不碰音频硬件
        return
    _ACTIVATED = True
    if want_simulate():
        os.environ.pop("SDL_AUDIODRIVER", None)
        os.environ.pop("SDL_AUDIODEV", None)
    else:
        os.environ["SDL_AUDIODRIVER"] = "alsa"
        # 不强制 SDL_AUDIODEV，交给 SDL/ALSA 默认配置（default 自带 plug 转换）
        os.environ.pop("SDL_AUDIODEV", None)


def is_activated() -> bool:
    """spi_lcd.init() 用来判断是否跳过 dummy 音频驱动。"""
    return _ACTIVATED


def init_mixer(frequency=None):
    """确认 pygame.mixer 处于可用状态，返回是否成功。

    关键：若 mixer 已初始化则直接复用，绝不 quit 再 init——每次
    mixer 开关都会让功放产生开关机爆音。prepare() 已在 pygame.init()
    阶段设定好驱动，这里通常不需要再动设备。
    """
    import pygame
    prepare()
    try:
        if pygame.mixer.get_init():
            return True
        if frequency is None:
            frequency = 44100 if want_simulate() else 48000
        pygame.mixer.init(frequency=frequency, size=-16, channels=2)
        return bool(pygame.mixer.get_init())
    except Exception:
        return False


_SUSTAIN = None
_SUSTAIN_CHANNEL = None


def sustain_device():
    """真机上用一段静音循环让 dmix/ALSA 设备全程保持打开，避免进出游戏时开关功放。

    配合 Pi 上的 /etc/asound.conf（default = plug + dmix）：启动器和子游戏
    共享同一设备，静音循环额外保证 dmix 不会被最后一个客户端关闭。
    只在 mixer 已就绪时调用；失败静默降级，不影响游戏逻辑。
    退出时仍由调用方的 pygame.quit() 统一关闭设备（只关一次）。
    """
    global _SUSTAIN, _SUSTAIN_CHANNEL
    if is_no_audio() or want_simulate():
        return
    try:
        import pygame
        if not pygame.mixer.get_init():
            return
        if (_SUSTAIN_CHANNEL is not None
                and getattr(_SUSTAIN_CHANNEL, "get_busy", lambda: False)()):
            return
        if _SUSTAIN is None:
            buffer = io.BytesIO()
            with wave.open(buffer, "wb") as source:
                source.setnchannels(2)
                source.setsampwidth(2)
                source.setframerate(48000)
                source.writeframes(b"\x00" * (48000 * 2 * 2 // 10))  # 0.1 秒静音
            buffer.seek(0)
            _SUSTAIN = pygame.mixer.Sound(file=buffer)
        _SUSTAIN_CHANNEL = _SUSTAIN.play(loops=-1)
        if _SUSTAIN_CHANNEL is not None:
            _SUSTAIN_CHANNEL.set_volume(0.0)
    except Exception:
        pass


def discover_sounds(media_dir, music=None):
    """扫描目录下的音频文件，返回去掉扩展名的名字列表（按名字排序）。"""
    try:
        entries = os.listdir(media_dir)
    except OSError:
        return []
    names = set()
    for entry in entries:
        stem, extension = os.path.splitext(entry)
        if extension.lower() in SOUND_EXTENSIONS:
            if music and stem == music:
                continue
            names.add(stem)
    return sorted(names)


class GameAudio:
    """通用音效播放器。

    media_dir : 音频文件目录；sounds 为 None 时自动扫描该目录全部音频。
    music     : 循环背景乐文件名（不含扩展名），可选。
    frequency : 强制采样率；None 时按环境取 44100（模拟）/ 48000（真机）。
    stream_music : True 时用 pygame.mixer.music 流式播放背景乐，避免启动时
                   把整首曲子解码进内存（树莓派上这一项可能耗时数百毫秒）。
    """

    def __init__(self, media_dir, sounds=None, music=None, frequency=None,
                 fade_in_ms=FADE_IN_MS, music_fade_in_ms=MUSIC_FADE_IN_MS,
                 stream_music=False):
        self.media_dir = media_dir
        self.music_name = music
        self.sounds = {}
        self.music = None
        self.music_streaming = False
        self.enabled = False
        self.backend = "silent"
        self.fade_in_ms = max(0, int(fade_in_ms))
        self.music_fade_in_ms = max(0, int(music_fade_in_ms))
        if is_no_audio():
            return
        if sounds is None:
            sounds = discover_sounds(media_dir, music)
        if not init_mixer(frequency):
            return
        self.sounds = {name: sound for name in sounds
                       if (sound := self._load(name)) is not None}
        if music:
            if stream_music:
                # 流式加载只解析文件头，解码推迟到播放时按需进行；
                # 相比 mixer.Sound() 全量解码，能显著缩短启动等待。
                path = self._path(music)
                if path is not None:
                    try:
                        import pygame
                        pygame.mixer.music.load(path)
                        self.music_streaming = True
                    except Exception:
                        self.music_streaming = False
            if not self.music_streaming:
                self.music = self._load(music)
        self.enabled = bool(self.sounds or self.music or self.music_streaming)
        self.backend = "system" if is_simulate() else "alsa"

    def _path(self, name):
        for extension in SOUND_EXTENSIONS:
            path = os.path.join(self.media_dir, name + extension)
            if os.path.exists(path):
                return path
        return None

    def _load(self, name):
        path = self._path(name)
        if path is None:
            return None
        try:
            import pygame
            sound = pygame.mixer.Sound(path)
            sound_settings.apply(sound, "sfx")
            return sound
        except Exception:
            return None

    def play(self, name, loops=0):
        if not self.enabled:
            return
        sound = self.sounds.get(name)
        if sound is not None:
            try:
                sound.play(loops=loops, fadein=self.fade_in_ms)
            except TypeError:
                # 极老的 pygame 版本不支持 fadein，退回无淡入
                try:
                    sound.play(loops=loops)
                except Exception:
                    pass
            except Exception:
                pass

    def start_music(self):
        if not self.enabled:
            return
        if self.music_streaming:
            try:
                import pygame
                try:
                    pygame.mixer.music.play(loops=-1, fade_ms=self.music_fade_in_ms)
                except TypeError:
                    pygame.mixer.music.play(loops=-1)
            except Exception:
                pass
            return
        if self.music is None:
            return
        try:
            self.music.play(loops=-1, fadein=self.music_fade_in_ms)
        except TypeError:
            try:
                self.music.play(loops=-1)
            except Exception:
                pass
        except Exception:
            pass

    def stop_music(self):
        if self.music_streaming:
            try:
                import pygame
                pygame.mixer.music.stop()
            except Exception:
                pass
        for sound in list(self.sounds.values()) + ([self.music] if self.music else []):
            try:
                sound.stop()
            except Exception:
                pass

    def close(self):
        # 先把每个音源音量归零，再整体淡出后停止，最后才让调用方 pygame.quit()
        # 关闭 ALSA 设备。功放在设备关闭瞬间对直流突变很敏感，静音到位能明显减小
        # 退出时的"啪"声；这一步必须在 pygame.quit() 之前调用才有效。
        if not self.enabled:
            return
        try:
            import time
            import pygame
            for source in list(self.sounds.values()) + ([self.music] if self.music else []):
                try:
                    source.set_volume(0.0)
                except Exception:
                    pass
            if self.music_streaming:
                pygame.mixer.music.fadeout(self.fade_in_ms)
            pygame.mixer.fadeout(FADE_IN_MS)
            time.sleep(FADE_IN_MS / 1000.0 + 0.02)
        except Exception:
            pass
        self.stop_music()
