"""实时变声 DSP（纯 numpy，无 scipy / librosa / 模型）。

链路：输入 16 kHz 单声道 float32 块
  -> 相位声码器做音高搬移（pitch shift，不改语速）
  -> 倒谱谱包络搬移做共振峰变换（formant，决定"像小孩还是像大人"）
  -> 环形调制 / 失真等特效
  -> 噪声门 + 软限幅
  -> 输出同长度 float32 块

设计要点（为什么这么选）：
- 16 kHz 内部处理：人声带宽 < 8 kHz，对变声玩具足够；FFT 开销只有 48 kHz 的 1/3。
- FFT_SIZE=256 / HOP=64（4 ms）：分析窗前瞻 192 样本 = 12 ms，比 512 点的 24 ms
  更适合实时；Pi Zero 2 W 上每帧约 1 ms，实时占用 < 20% 单核。
- 相位声码器用"插值式 bin 搬移"而非散射：连续无空洞、无需冲突处理，且
  syn_phase 状态逐帧累积，避免每帧重置相位导致的嘶哑金属声。
"""
import math

import numpy as np

RATE = 16000
FFT_SIZE = 256
HOP = 64
BINS = FFT_SIZE // 2 + 1
_LOOKAHEAD = FFT_SIZE - HOP          # 192 样本 = 12 ms 固有算法延时
_CEP_CUTOFF = 18                     # 倒谱低阶保留数，越大包络越贴近原始谱线
_TWO_PI = 2.0 * np.pi

# Hann 窗在 75% 重叠（hop=N/4）时重叠相加增益为 1.5，归一化到 1.0
WINDOW = (np.hanning(FFT_SIZE) / 1.5).astype(np.float32)
_BIN_INDEX = np.arange(BINS, dtype=np.float64)
_EXPECTED = _TWO_PI * HOP * _BIN_INDEX / FFT_SIZE   # 每个 bin 的理论相位增量(rad/hop)

# ---------------------------------------------------------------------------
# 音色预设：音高 + 共振峰两个独立维度，才能做出真正不同的音色
# ---------------------------------------------------------------------------
PRESETS = (
    {"name": "原声",   "desc": "不改变声音",       "semitones": 0,   "formant": 1.00, "fx": "none",   "fx_hz": 0},
    {"name": "女声",   "desc": "清亮柔和",         "semitones": 5,   "formant": 1.10, "fx": "none",   "fx_hz": 0},
    {"name": "萝莉",   "desc": "尖细甜美",         "semitones": 8,   "formant": 1.20, "fx": "none",   "fx_hz": 0},
    {"name": "萌娃",   "desc": "小小奶音",         "semitones": 10,  "formant": 1.28, "fx": "none",   "fx_hz": 0},
    {"name": "花栗鼠", "desc": "超快小尖嗓",       "semitones": 13,  "formant": 1.32, "fx": "none",   "fx_hz": 0},
    {"name": "少年",   "desc": "略低沉",           "semitones": -2,  "formant": 0.98, "fx": "none",   "fx_hz": 0},
    {"name": "大叔",   "desc": "低沉浑厚",         "semitones": -5,  "formant": 0.90, "fx": "none",   "fx_hz": 0},
    {"name": "恶魔",   "desc": "低沉带嘶哑",       "semitones": -8,  "formant": 0.88, "fx": "distort", "fx_hz": 0},
    {"name": "机器人", "desc": "金属电子味",       "semitones": 0,   "formant": 1.00, "fx": "ring",   "fx_hz": 55},
    {"name": "外星人", "desc": "颤动的异星音",     "semitones": 3,   "formant": 1.00, "fx": "ring",   "fx_hz": 28},
)

# 噪声门只看语音带（120~3600 Hz）的 RMS，避开直流/低频漂移误开，
# 因此门限可设得足够低，轻声说话也能出声；门关闭时切断啸叫环路。
_GATE_HP_ALPHA = math.exp(-2.0 * math.pi * 120.0 / RATE)
_GATE_LP_ALPHA = 1.0 - math.exp(-2.0 * math.pi * 3600.0 / RATE)
GATE_THRESHOLD = 0.003
GATE_ATTACK = 0.35          # 门增益上升系数（每块）
GATE_RELEASE = 0.12         # 门增益下降系数（每块）
OUTPUT_GAIN = 0.72          # 输出总增益上限，给回授留余量
LIMIT_DRIVE = 1.3


def _principal(value):
    """把相位差折回 [-pi, pi]。"""
    return (value + np.pi) % _TWO_PI - np.pi


class VoiceProcessor:
    """流式变声器；process() 输出与输入等长，方便直接对接音频 I/O。"""

    def __init__(self, preset=None):
        self.in_buf = np.zeros(_LOOKAHEAD, dtype=np.float32)   # 预填充，保证首块就有输出
        self.ola = np.zeros(FFT_SIZE + HOP, dtype=np.float32)
        self.analysis_phase = None
        self.synth_phase = np.zeros(BINS, dtype=np.float64)
        self.gate = 0.0
        self.gate_hp_x = 0.0
        self.gate_hp_y = 0.0
        self.gate_lp_y = 0.0
        self.fx_phase = 0.0
        self.sample_index = 0
        self.level_in = 0.0
        self.level_out = 0.0
        self.set_preset(preset or PRESETS[0])

    def set_preset(self, preset):
        self.preset = preset
        self.alpha = float(2.0 ** (preset["semitones"] / 12.0))
        self.beta = float(preset["formant"])
        self.fx = preset["fx"]
        self.fx_hz = float(preset["fx_hz"])

    def reset(self):
        self.in_buf = np.zeros(_LOOKAHEAD, dtype=np.float32)
        self.ola = np.zeros(FFT_SIZE + HOP, dtype=np.float32)
        self.analysis_phase = None
        self.synth_phase = np.zeros(BINS, dtype=np.float64)
        self.gate = 0.0
        self.gate_hp_x = 0.0
        self.gate_hp_y = 0.0
        self.gate_lp_y = 0.0
        self.fx_phase = 0.0
        self.sample_index = 0
        self.level_in = 0.0
        self.level_out = 0.0

    # -- 单帧 ---------------------------------------------------------------
    def _frame(self, frame):
        spectrum = np.fft.rfft(frame * WINDOW)
        mag = np.abs(spectrum)
        phase = np.angle(spectrum)

        if self.analysis_phase is None:
            omega = _EXPECTED.copy()
        else:
            # 瞬时相位增量 = 理论增量 + 相位偏差（ folded 到 ±pi ）
            omega = _EXPECTED + _principal(phase - self.analysis_phase - _EXPECTED)
        self.analysis_phase = phase

        # 共振峰：倒谱低阶平滑出谱包络，再沿频率轴按 beta 缩放
        if self.beta != 1.0:
            cep = np.fft.irfft(np.log(mag + 1e-7), n=FFT_SIZE)
            low = np.zeros_like(cep)
            cut = _CEP_CUTOFF
            low[:cut + 1] = cep[:cut + 1]
            low[-cut:] = cep[-cut:]
            env = np.exp(np.fft.rfft(low).real)
            env_shift = np.interp(_BIN_INDEX / self.beta, _BIN_INDEX, env)
            mag = np.clip(mag * env_shift / (env + 1e-7), 0.0, mag * 8.0)

        # 音高：输出 bin k 取自输入 bin k/alpha；频率相应放大 alpha
        if self.alpha != 1.0:
            src = _BIN_INDEX / self.alpha
            amp = np.interp(src, _BIN_INDEX, mag, right=0.0)
            omega_src = np.interp(src, _BIN_INDEX, omega, right=0.0)
            self.synth_phase = (self.synth_phase + omega_src * self.alpha) % _TWO_PI
            spectrum = amp * np.exp(1j * self.synth_phase)
        else:
            spectrum = mag * np.exp(1j * phase)

        return np.fft.irfft(spectrum, n=FFT_SIZE).astype(np.float32) * WINDOW

    # -- 流式入口 -----------------------------------------------------------
    def process(self, block):
        """处理任意长度 float32 块，返回等长 float32 块。"""
        block = np.asarray(block, dtype=np.float32).ravel()
        if block.size == 0:
            return block
        self.in_buf = np.concatenate((self.in_buf, block))
        pieces = []
        while self.in_buf.size >= FFT_SIZE:
            frame = self.in_buf[:FFT_SIZE]
            self.in_buf = self.in_buf[HOP:]
            self.ola[:FFT_SIZE] += self._frame(frame)
            pieces.append(self.ola[:HOP].copy())
            self.ola = np.concatenate((self.ola[HOP:], np.zeros(HOP, dtype=np.float32)))
        if not pieces:
            return np.zeros(block.size, dtype=np.float32)
        out = np.concatenate(pieces)[:block.size]
        if out.size < block.size:
            out = np.pad(out, (0, block.size - out.size))

        rms_in = float(np.sqrt(np.mean(block * block)))
        self.level_in = 0.8 * self.level_in + 0.2 * rms_in
        # 门控只统计语音带 RMS：120 Hz 高通 + 3600 Hz 低通，
        # 直流偏置、风扇/低频漂移和高频嘶声都不会误开噪声门。
        hp, lp, px, acc = self.gate_hp_y, self.gate_lp_y, self.gate_hp_x, 0.0
        for x in block:
            hp = _GATE_HP_ALPHA * (hp + x - px)
            px = x
            lp = _GATE_LP_ALPHA * hp + (1.0 - _GATE_LP_ALPHA) * lp
            acc += lp * lp
        self.gate_hp_x, self.gate_hp_y, self.gate_lp_y = px, hp, lp
        rms_gate = math.sqrt(acc / block.size)
        target = 1.0 if rms_gate > GATE_THRESHOLD else 0.0
        rate = GATE_ATTACK if target > self.gate else GATE_RELEASE
        self.gate += (target - self.gate) * rate
        out = out * self.gate

        # 特效（时域，作用于已合成的输出块）
        if self.fx == "ring" and self.fx_hz > 0:
            n = out.size
            t = (self.sample_index + np.arange(n)) / float(RATE)
            out = (out * np.sin(_TWO_PI * self.fx_hz * t)).astype(np.float32)
        elif self.fx == "distort":
            out = (np.tanh(out * 3.5) / np.tanh(3.5)).astype(np.float32)
        self.sample_index += out.size

        out = (np.tanh(out * LIMIT_DRIVE) * OUTPUT_GAIN).astype(np.float32)
        self.level_out = 0.8 * self.level_out + 0.2 * float(np.sqrt(np.mean(out * out)))
        return out


def process_offline(signal, preset, block_size=HOP):
    """离线整段处理（自检/测试用），自动 flush 尾部。"""
    processor = VoiceProcessor(preset)
    signal = np.asarray(signal, dtype=np.float32)
    out = np.zeros(signal.size + FFT_SIZE, dtype=np.float32)
    for start in range(0, signal.size, block_size):
        chunk = signal[start:start + block_size]
        result = processor.process(chunk)
        out[start:start + chunk.size] = result
    return out[:signal.size]
