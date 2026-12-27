"""实时变声器：先选音色，按 K3 启动后麦克风取声、实时变换并从喇叭输出。

操作：K1/K2 选音色（运行中也可实时换），K3 短按启动/停止，长按 K3 返回。
遵循项目惯例：spi_lcd 显示、GPIOButtons / SimulatedHold 按键、ui_theme 配色。
"""
import math
import os
import sys
import time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.dirname(BASE_DIR)
sys.path.insert(0, ROOT_DIR)
sys.path.insert(0, BASE_DIR)

from common import spi_lcd, ui_theme          # noqa: E402
from common.button_input import GPIOButtons, QUIT_HOLD_SECONDS  # noqa: E402

import dsp                                   # noqa: E402
import audio_io                               # noqa: E402

SIMULATE = spi_lcd.is_simulate()
if SIMULATE:
    # 模拟环境要真正出声：必须在 pygame.init()（由 spi_lcd.init() 内部调用）
    # 之前声明需要声音，让 SDL 走系统声卡而不是 dummy；并预设 mixer 采样率
    # 与 DSP 的 16 kHz 一致（Sound(buffer=) 依赖该格式）。
    from common import audio as _audio        # noqa: E402
    _audio.prepare()
    import pygame as _pg                      # noqa: E402
    _pg.mixer.pre_init(audio_io.RATE, -16, 2, 1024)
    spi_lcd.WINDOW_SCALE = 2
# 真机不调用 prepare()：仍走 aplay 直接输出，pygame 保持 dummy，
# 避免 pygame 抢占 ALSA 设备。

if "--landscape" in sys.argv:
    os.environ["POKEMON_PORTRAIT"] = "0"
elif spi_lcd.is_simulate() and "POKEMON_PORTRAIT" not in os.environ:
    os.environ["POKEMON_PORTRAIT"] = "1"

screen = spi_lcd.init()
import pygame                                 # noqa: E402

WIDTH, HEIGHT = screen.get_size()
PORTRAIT = HEIGHT > WIDTH
ST = ui_theme.style()
BG, PANEL, PANEL_HI = ST["bg"], ST["panel"], ST["panel_hi"]
INK, MUTED, ACCENT = ST["text"], ST["sub"], ST["accent"]
TITLE, DECO, HINT_BG = ST["title"], ST["deco"], ST["hint_bg"]
CORAL = (244, 136, 119)
MINT = (120, 211, 175)
GOLD = (244, 197, 108)
PAPER = (255, 248, 224)   # 底部提示条固定浅色：主题 panel 在深色风格下也是深色

F_TITLE = spi_lcd.load_font(20 if WIDTH <= 240 else 18)
F_NAME = spi_lcd.load_font(30 if PORTRAIT else 26)
F_BODY = spi_lcd.load_font(14 if WIDTH <= 240 else 13)
F_SMALL = spi_lcd.load_font(11 if WIDTH <= 240 else 11)
F_HINT = spi_lcd.load_font(12 if WIDTH <= 240 else 11)

BLOCKS_PER_FRAME = 2       # 后端未实现 blocks_needed() 时的默认每帧块数；
                           # 真机 AlsaPipeStream 与模拟 PygameSpeakerStream 均按墙钟给出块数，
                           # 保证 30 fps UI 循环下音频仍以 1.0 倍实时速度采/放
HINT_Y = HEIGHT - 14


class VoiceChanger:
    def __init__(self):
        self.page = "select"
        self.index = 0
        self.processor = dsp.VoiceProcessor(dsp.PRESETS[0])
        self.stream = None
        self.error = ""
        self.proc_ms = 0.0

    @property
    def preset(self):
        return dsp.PRESETS[self.index]

    def cycle(self, step):
        self.index = (self.index + step) % len(dsp.PRESETS)
        self.processor.set_preset(self.preset)

    def start(self):
        try:
            self.stream = audio_io.open_stream(spi_lcd.is_simulate())
            self.processor.reset()
            self.processor.set_preset(self.preset)
            self.page = "running"
            self.error = ""
        except Exception as exc:
            self.error = str(exc)
            self.page = "error"
            self.stop_stream()

    def stop_stream(self):
        if self.stream is not None:
            try:
                self.stream.stop()
            except Exception:
                pass
            self.stream = None

    def stop(self):
        self.stop_stream()
        self.page = "select"

    def pump_audio(self):
        """处理若干音频块；返回是否发生错误。"""
        if self.page != "running" or self.stream is None:
            return False
        # 按墙钟驱动播放的后端（pygame 扬声器）自己给出本帧应产出的块数，
        # 让产出速率追平真实播放速率；其余后端沿用固定 BLOCKS_PER_FRAME。
        budget = self.stream.blocks_needed()
        if budget is None:
            budget = BLOCKS_PER_FRAME
        for _ in range(budget):
            if not self.stream.ready():
                break
            started = time.perf_counter()
            try:
                incoming = self.stream.read()
                outgoing = self.processor.process(incoming)
                self.stream.write(outgoing)
            except Exception as exc:
                self.error = str(exc)
                self.page = "error"
                self.stop_stream()
                return True
            cost = (time.perf_counter() - started) * 1000.0
            self.proc_ms = 0.9 * self.proc_ms + 0.1 * cost
        return False

    def handle(self, action):
        if action in ("BACK", "QUIT"):
            return "EXIT"
        if action == "K1":
            self.cycle(-1)
        elif action == "K2":
            self.cycle(1)
        elif action == "K3":
            if self.page == "select":
                self.start()
            elif self.page == "running":
                self.stop()
            else:
                self.error = ""
                self.page = "select"
        return None


class VoiceDisplay:
    def __init__(self, surface):
        self.screen = surface
        self.hint_rects = []
        self.clock = pygame.time.Clock()
        self.card = pygame.Rect(12, 40, WIDTH - 24, HEIGHT - 40 - 32)
        self.compact = self.card.height < 200
        # load_font 每次都会重新读字体文件，只在这里构造一次
        self.f_name = spi_lcd.load_font(24 if self.compact else 30)
        self.f_body = spi_lcd.load_font(13 if self.compact else 14)
        self.f_small = spi_lcd.load_font(10 if self.compact else 11)

    def text(self, value, font, color, pos, outline=None):
        image = font.render(value, True, color)
        rect = image.get_rect(center=pos) if isinstance(pos, tuple) else image.get_rect(topleft=pos)
        if outline:
            shadow = font.render(value, True, outline)
            self.screen.blit(shadow, (rect.x + 1, rect.y + 1))
            self.screen.blit(shadow, (rect.x - 1, rect.y - 1))
        self.screen.blit(image, rect)
        return rect

    def bar(self, x, y, width, height, value, color):
        pygame.draw.rect(self.screen, DECO, (x, y, width, height), border_radius=3)
        fill = int(width * max(0.0, min(1.0, value)))
        if fill > 0:
            pygame.draw.rect(self.screen, color, (x, y, fill, height), border_radius=3)

    def draw_hint(self, text):
        pygame.draw.rect(self.screen, HINT_BG, (0, HEIGHT - 27, WIDTH, 27))
        # 浅色字压在深色条上，不加描边（深色描边会形成重影/锯齿）
        self.text(text, F_HINT, PAPER, (WIDTH // 2, HINT_Y))
        self.hint_rects = spi_lcd.text_button_rects(
            text, F_HINT, HINT_Y - F_HINT.get_height() // 2)

    def draw(self, game, now):
        """按卡片高度比例排布，竖屏 240x320 与横屏 320x240 都不会溢出。"""
        self.screen.fill(BG)
        self.text("变声器", F_TITLE, TITLE, (WIDTH // 2, 22))

        card = self.card
        pygame.draw.rect(self.screen, PANEL, card, border_radius=8)
        pygame.draw.rect(self.screen, ACCENT, card, 2, border_radius=8)
        cx = card.centerx
        h = card.height
        compact = self.compact
        y = lambda r: card.y + int(h * r)
        f_name, f_body, f_small = self.f_name, self.f_body, self.f_small

        if game.page == "error":
            self.text("音频设备启动失败", f_body, CORAL, (cx, y(0.20)))
            for i, line in enumerate(_wrap(game.error, 26)):
                self.text(line, f_small, INK, (cx, y(0.36) + i * (14 if compact else 18)))
            self.text("按 K3 返回重试", f_small, MUTED, (cx, y(0.88)))
            self.draw_hint("K1 / K2 选音色 · K3 返回")
            return

        p = game.preset
        self.text(p["name"], f_name, ACCENT, (cx, y(0.17)))
        self.text(p["desc"], f_body, INK, (cx, y(0.31)))
        semi = p["semitones"]
        self.text("音高 %s%d 半音   声道 ×%.2f" % ("+" if semi > 0 else "", semi, p["formant"]),
                  f_small, MUTED, (cx, y(0.43)))

        total = len(dsp.PRESETS)
        gap = min(12, (card.width - 30) // total)
        start_x = cx - (total - 1) * gap // 2
        dot_y = y(0.52)
        for i in range(total):
            color = ACCENT if i == game.index else DECO
            pygame.draw.circle(self.screen, color, (start_x + i * gap, dot_y),
                               4 if i == game.index else 2)

        if game.page == "running":
            pulse = 0.5 + 0.5 * math.sin(now * 5)
            pygame.draw.circle(self.screen, CORAL, (cx, y(0.61)), 6 if pulse > 0.6 else 4)
            self.text("示例人声 · 变声中", f_body, CORAL, (cx, y(0.70)))
            bar_x, bar_w = card.x + 22, card.width - 44
            bar_h = 8 if compact else 10
            self.text("输入", f_small, MUTED, (bar_x + 14, y(0.78) + bar_h // 2))
            self.bar(bar_x + 32, y(0.78), bar_w - 32, bar_h,
                     game.processor.level_in * 12, MINT)
            self.text("输出", f_small, MUTED, (bar_x + 14, y(0.88) + bar_h // 2))
            self.bar(bar_x + 32, y(0.88), bar_w - 32, bar_h,
                     game.processor.level_out * 12, GOLD)
            self.draw_hint("K1 上一种 · K2 下一种 · K3 停止")
        else:
            if SIMULATE:
                # 电脑上没有 I2S 麦克风，用一段固定人声当"虚拟麦克风"循环演示。
                # 明确写出音源，避免被误认为是从电脑 MIC 实时取声。
                self.text("按 K3 启动，听听音色效果", f_body, INK, (cx, y(0.68)))
                self.text("音源：示例人声循环播放，非麦克风", f_small, MUTED, (cx, y(0.79)))
                self.text("变声后从扬声器播放「%s」" % p["name"], f_small, MUTED, (cx, y(0.88)))
            else:
                self.text("按 K3 启动麦克风", f_body, INK, (cx, y(0.68)))
                self.text("对着麦克风说话，声音会实时变成", f_small, MUTED, (cx, y(0.79)))
                self.text("「%s」从喇叭传出" % p["name"], f_small, MUTED, (cx, y(0.88)))
            if not compact:
                self.text("共 %d 种音色" % total, f_small, MUTED, (cx, y(0.94)))
            self.draw_hint("K1 上一种 · K2 下一种 · K3 启动")


def _wrap(text, limit):
    return [text[i:i + limit] for i in range(0, len(text), limit)][:4] or [""]


def event_action(event, display):
    if event.type == pygame.QUIT:
        return "QUIT"
    if event.type == pygame.KEYDOWN:
        if event.key in (pygame.K_ESCAPE, pygame.K_q, pygame.K_BACKSPACE):
            return "QUIT"
        if event.key in (pygame.K_1, pygame.K_KP1, pygame.K_LEFT):
            return "K1"
        if event.key in (pygame.K_2, pygame.K_KP2, pygame.K_RIGHT):
            return "K2"
        if event.key in (pygame.K_3, pygame.K_KP3, pygame.K_RETURN):
            return "K3"
        return None
    if event.type == pygame.MOUSEBUTTONDOWN and event.button == 1:
        return spi_lcd.button_from_mouse(event, display.hint_rects)
    return None


def self_test():
    """不依赖音频硬件的 DSP 自检：基频偏移、时长不变、无异常值、各音色有效。"""
    import numpy as np
    duration, f0 = 0.6, 160.0
    t = np.arange(int(dsp.RATE * duration)) / float(dsp.RATE)
    sig = (np.sin(2 * math.pi * f0 * t) + 0.5 * np.sin(2 * math.pi * 2 * f0 * t)
           + 0.25 * np.sin(2 * math.pi * 3 * f0 * t)).astype(np.float32) * 0.5

    def dominant(signal):
        win = signal[:4096] * np.hanning(min(4096, signal.size))
        spec = np.abs(np.fft.rfft(win))
        return float(np.argmax(spec) * dsp.RATE / 4096.0)

    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok), detail))
        print(("PASS  " if ok else "FAIL  ") + name + ("   " + detail if detail else ""))

    base = dominant(sig)
    check("合成基频接近 160 Hz", abs(base - f0) < 12, "%.1f Hz" % base)
    flat = dsp.process_offline(sig, dsp.PRESETS[0])
    check("原声时长不变", flat.size == sig.size)
    check("原声无 NaN/爆音", bool(np.isfinite(flat).all() and np.max(np.abs(flat)) <= 1.01))

    for preset in dsp.PRESETS:
        out = dsp.process_offline(sig, preset)
        ok = (out.size == sig.size and bool(np.isfinite(out).all())
              and np.max(np.abs(out)) <= 1.01)
        check("音色 %-4s 输出有效" % preset["name"], ok,
              "峰值 %.3f" % float(np.max(np.abs(out))))
        if preset["fx"] == "none" and preset["semitones"] > 0:
            shifted = dominant(out[2048:])
            expected = f0 * dsp.VoiceProcessor(preset).alpha
            check("音色 %-4s 音高上移" % preset["name"],
                  shifted > base * 1.05, "%.0f Hz (期望~%.0f)" % (shifted, expected))
    check("静音被噪声门抑制",
          float(np.max(np.abs(dsp.process_offline(
              np.zeros(2048, np.float32), dsp.PRESETS[2])))) < 0.001)
    failed = [name for name, ok, _ in results if not ok]
    print("\n%d/%d 通过" % (len(results) - len(failed), len(results)))
    return 1 if failed else 0


def main():
    if "--self-test" in sys.argv:
        try:
            return self_test()
        finally:
            pygame.quit()
    if spi_lcd.is_simulate():
        pygame.display.set_caption("变声器 · SPI LCD 模拟")

    buttons = None
    try:
        if not spi_lcd.is_simulate():
            import RPi.GPIO as gpio
            buttons = GPIOButtons(gpio, long_action="BACK")
    except Exception as exc:
        print("GPIO 初始化失败：%s" % exc)

    hold = spi_lcd.SimulatedHold("K3", "BACK", QUIT_HOLD_SECONDS)
    game = VoiceChanger()
    display = VoiceDisplay(screen)
    try:
        while True:
            game.pump_audio()
            display.draw(game, pygame.time.get_ticks() / 1000.0)
            if not spi_lcd.present(poll_events=False):
                break
            display.clock.tick(30)
            if buttons is None:
                actions = [hold.process_event(event, event_action(event, display))
                           for event in pygame.event.get()]
                actions.append(hold.poll())
            else:
                actions = buttons.poll()
            exit_now = False
            for action in actions:
                if action and game.handle(action) == "EXIT":
                    exit_now = True
                    break
            if exit_now:
                break
    finally:
        game.stop_stream()
        if buttons is not None:
            buttons.cleanup()
        pygame.quit()
    return 0


if __name__ == "__main__":
    sys.exit(main())
