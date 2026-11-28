# -*- coding: utf-8 -*-
"""段级后处理：去边静音 → 统一响度 → 拼接时淡入淡出 → 整章响度归一。

为什么需要（有声书最容易被听出来的"不专业"）：
  · 每一段是**独立**合成的，模型给的电平天然有 ±3~6 dB 的抖动。
    直接首尾相接，听感就是"这段声音忽大忽小"，比音色本身更刺耳。
  · 段尾常有几百毫秒空白，段首有时又带一点残响/气口；
    段间再固定塞 0.45s 纯 0 静音，接缝处会有"啪"的爆音（硬切到 0）。
  · 整章/整本用 ffmpeg loudnorm 两遍法统一到 -18 LUFS / -1.5 dBTP，
    这是有声书的通行投放标准（ACX 要求 -23~-18 LUFS）。

所有处理都只动**电平与边缘**，不碰音色、不做时间伸缩。
"""
import json
import os
import re
import subprocess

import numpy as np

SR = 24000
FRAME = 0.02


def _frames(w, sr, frame=FRAME):
    m = int(frame * sr)
    n = len(w) // m
    if n <= 0:
        return np.zeros(0), m
    return w[:n * m].reshape(n, m).astype(np.float64), m


def _frame_db(w, sr, frame=FRAME):
    fr, m = _frames(w, sr, frame)
    if len(fr) == 0:
        return np.array([-120.0]), m
    return 20 * np.log10(np.sqrt((fr ** 2).mean(axis=1)) + 1e-12), m


def speech_level_dbfs(w, sr):
    """语音电平（dBFS）：取有声帧 RMS 的 75% 分位。

    不用整段 RMS：段里有长停顿/气口时整段 RMS 会被拉低，
    结果"停顿多的段"被整体推响，段间反而更不一致。
    """
    db, _ = _frame_db(w, sr)
    if len(db) == 0:
        return -120.0
    top = db[db > np.percentile(db, 55)]
    if len(top) == 0:
        return float(np.max(db))
    return float(np.percentile(top, 75))


def trim_edges(w, sr, lead=0.05, tail=0.15, rel_db=-32.0):
    """去掉段首多余静音、保留自然的段尾余韵。"""
    w = np.asarray(w, np.float32)
    if len(w) < int(0.1 * sr):
        return w
    db, m = _frame_db(w, sr)
    floor = float(np.percentile(db, 20))
    thr = max(-55.0, max(floor + 10.0, float(np.percentile(db, 95)) + rel_db))
    sp = db > thr
    if not sp.any():
        return w
    first = int(np.argmax(sp))
    last = len(sp) - int(np.argmax(sp[::-1]))
    a = max(0, first * m - int(lead * sr))
    b = min(len(w), last * m + int(tail * sr))
    return w[a:b]


def normalize_level(w, sr, target_dbfs=-20.0, peak_ceil_dbfs=-1.5):
    """把语音电平推到 target，同时不让峰值越界（越界就整体退让，不削波）。"""
    w = np.asarray(w, np.float32)
    if len(w) == 0:
        return w
    cur = speech_level_dbfs(w, sr)
    if cur <= -90:
        return w
    gain_db = target_dbfs - cur
    peak = float(np.max(np.abs(w))) + 1e-9
    ceil = 10 ** (peak_ceil_dbfs / 20.0)
    if peak * (10 ** (gain_db / 20.0)) > ceil:
        gain_db = 20 * np.log10(ceil / peak)
    return np.clip(w * (10 ** (gain_db / 20.0)), -1.0, 1.0)


def polish(w, sr, target_dbfs=-20.0):
    """段级标准后处理：去边静音 + 统一语音电平。"""
    return normalize_level(trim_edges(w, sr), sr, target_dbfs=target_dbfs)


def fade(w, sr, fade_in=0.0, fade_out=0.0):
    w = np.asarray(w, np.float32).copy()
    n_in = min(len(w), int(fade_in * sr))
    n_out = min(len(w), int(fade_out * sr))
    if n_in > 1:
        w[:n_in] *= np.linspace(0.0, 1.0, n_in, dtype=np.float32) ** 0.5
    if n_out > 1:
        w[-n_out:] *= np.linspace(1.0, 0.0, n_out, dtype=np.float32) ** 0.5
    return w


def join(parts, sr, gap_sec=0.45, fade_in=0.008, fade_out=0.012):
    """拼接：段尾淡出 + 静音 + 段首淡入，避免硬切到 0 的"啪"声。

    gap_sec 是每个接缝插入的纯静音长度。Qwen3-TTS 没有停顿时长参数，
    所以"停顿"全部由这里决定：一个值统一所有接缝（标点差异交给模型自己处理）。
    """
    n = len(parts)
    if not n:
        return np.zeros(0, np.float32)
    # 所有接缝长度相同：静音只分配一次（concatenate 会拷贝，复用一个数组是安全的）
    sil = np.zeros(int(max(0.0, float(gap_sec)) * sr), np.float32)
    out = []
    for i, p in enumerate(parts):
        p = np.asarray(p, np.float32)
        if i > 0:
            p = fade(p, sr, fade_in=fade_in)
        if i < n - 1:
            p = fade(p, sr, fade_out=fade_out)
        out.append(p)
        if i < n - 1 and len(sil):
            out.append(sil)
    return np.concatenate(out)


# ---------------------------------------------------------------- 整章响度
def rate_filter(rate, method='atempo'):
    """变速不变调的 filter 表达式。rate=1.0 时返回 None。

    · atempo      —— WSOLA，±15% 内频谱保真最好（实测 LTAS 偏差 0.5 dB，基频不变）
    · rubberband  —— 备选；同样准，但会把频谱改得更多（1.8~2.8 dB）
    注意 atempo 单元支持 0.5~2.0，超出范围要串联；本项目的范围 0.7~1.3 用单个即可。
    """
    try:
        r = float(rate)
    except (TypeError, ValueError):
        return None
    if not r or abs(r - 1.0) < 1e-4:
        return None
    r = min(max(r, 0.5), 2.0)
    if str(method).lower() == 'rubberband':
        return f'rubberband=tempo={r:.4f}:pitch=1:formant=preserved'
    return f'atempo={r:.4f}'


def loudnorm_file(ffmpeg, src, dst, i_lufs=-18.0, tp=-1.5, lra=11.0,
                  rate=None, rate_method='atempo'):
    """两遍 loudnorm：先测量再套用。失败就返回 False（调用方保留原文件）。

    可选先做变速（rate）：两遍都把变速串在 loudnorm 前面，
    这样"测量"是在变速后的信号上做的，增益不会算偏。

    注意 `encoding='utf-8', errors='replace'` 不能省：ffmpeg 在 Windows 上
    会把**中文路径**按 UTF-8 写进 stderr，而 Python 默认按 GBK 解码 → 读线程
    抛 UnicodeDecodeError（异常还发生在子线程里，很容易被误判成"loudnorm 不支持"）。
    中文书名的书因此静默跳过响度归一，正是这个坑。
    """
    rf = rate_filter(rate, rate_method)
    pre = (rf + ',') if rf else ''
    run_kw = dict(capture_output=True, text=True, encoding='utf-8', errors='replace',
                  stdin=subprocess.DEVNULL)          # 不继承终端 stdin，避免后台运行时卡住

    def _fail(msg, proc=None):
        tail = ' '.join((proc.stderr or '').split()[-12:]) if proc is not None else ''
        print(f'!! 响度归一失败：{msg}{" · " + tail if tail else ""}，保留原文件', flush=True)
        return False

    try:
        p = subprocess.run(
            [ffmpeg, '-hide_banner', '-i', src, '-af',
             f'{pre}loudnorm=I={i_lufs}:TP={tp}:LRA={lra}:print_format=json',
             '-f', 'null', '-'], timeout=600, **run_kw)
        m = re.search(r'\{[^{}]*"input_i"[^{}]*\}', p.stderr or '', re.S)
        if not m:
            return _fail('第一遍测量没有输出结果', p)
        d = json.loads(m.group(0))
        af = (f'{pre}loudnorm=I={i_lufs}:TP={tp}:LRA={lra}'
              f':measured_I={d["input_i"]}:measured_TP={d["input_tp"]}'
              f':measured_LRA={d["input_lra"]}:measured_thresh={d["input_thresh"]}'
              f':offset={d["target_offset"]}:linear=true')
        q = subprocess.run(
            [ffmpeg, '-hide_banner', '-y', '-i', src, '-af', af,
             '-ar', str(SR), '-ac', '1', dst], timeout=900, **run_kw)
        if q.returncode != 0 or not os.path.isfile(dst):
            return _fail(f'ffmpeg 退出码 {q.returncode}', q)
        return True
    except Exception as e:                                         # noqa: BLE001
        return _fail(str(e))
