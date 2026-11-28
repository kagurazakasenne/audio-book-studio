# -*- coding: utf-8 -*-
"""参考音频「体检 + 自动净化」。

为什么需要这一步（实测，不是猜）：
  一段典型的"随手录的"参考音频（10s / 44.1kHz 立体声）实测：
    · 峰值只有 **-26.8 dBFS**（几乎没录音电平），20% 分位帧能量 -56 dB
    · 47% 是静音，语音碎成 11 小段，前后还有 1.9s / 1.15s 的大段空白
    · 能量 84% 压在 1kHz 以下、4~8kHz 只有 1.5%（闷、缺齿音）
  Qwen3-TTS 的 ICL 克隆是**直接把参考音频的 codec token 当条件**喂进模型的，
  条件里有多少静音/噪声/失真，合成里就会继承多少：音色发薄、发闷、气场不对。

  更关键的是**语速**：实测合成语速 ≈ 7.2 字/秒，而正常有声书朗读是 4~5 字/秒。
  这个 7.2 不是模型自己选的，而是从参考音频学来的——
  参考音频「有效语音」只有 5.24s，用户填的参考文本却是 38 字（正常要读 8~9s），
  文本比音频长 1.6 倍 → 模型学到「38 个字要在 5 秒内念完」→ 全书一路赶。

本模块做两件事：
  1) `analyze()`  给参考音频打分并给出**可照做的中文建议**（电平/静音/语速/频响）；
  2) `prepare()` 产出一份干净的 24kHz 单声道参考（拉满电平、去首尾静音、
     压内部长停顿、限长、峰值归一），供克隆 prompt 使用，并缓存结果。
"""
import hashlib
import json
import os

import numpy as np
import soundfile as sf

SR = 24000
PREP_VERSION = 5          # 净化算法版本；改了要让缓存失效

# 目标参考音频的语音时长下限（秒）。官方建议 3 秒起，5~10 秒最稳。
MIN_SPEECH_SEC = 2.5
MAX_SPEECH_SEC = 12.0
MAX_OUT_SEC = 10.0
MAX_GAP_SEC = 0.20         # 内部停顿超过这个长度的截短到这个长度

# 中文朗读的合理字速区间（字/秒，按"有效语音时长"算）。
# 正常有声书 4~5；7.5 以上基本可以怀疑文本与音频不是同一段内容。
RATE_LO = 2.8
RATE_HI = 7.5
RATE_IDEAL = 4.6


def load24(path):
    import librosa
    w, sr = librosa.load(path, sr=SR, mono=True)
    return np.asarray(w, np.float32)


def frame_db(w, sr, frame=0.02):
    n = len(w) // int(frame * sr)
    if n <= 0:
        return np.array([-100.0]), int(frame * sr), 0
    m = int(frame * sr)
    fr = w[:n * m].reshape(n, m).astype(np.float64)
    return 20 * np.log10(np.sqrt((fr ** 2).mean(axis=1)) + 1e-12), m, n


def _vad(w, sr, frame=0.02):
    """自适应能量 VAD：门限同时看「底噪」和「语音电平」。

    不归一化就不能用固定阈值：用户录音电平可能低到 -27 dBFS（实测），
    也可能正常；固定阈值在两种情况下会一个全静音、一个把噪声当语音。
    所以这里用 dB 分位数：thr = max(底噪+10dB, 语音电平-30dB)，并保证
    至少比语音电平低 12dB。前提是调用方已经把峰值拉到 0.9 左右
    （`analyze()` 内部自己会做，`_repair()` 也做）。    """
    db, m, n = frame_db(w, sr, frame)
    if n == 0:
        return np.zeros(0, bool), db, m
    voice = float(np.percentile(db, 99))     # 近似"语音电平"
    floor = float(np.percentile(db, 10))     # 近似底噪
    thr = max(floor + 10.0, voice - 30.0)
    thr = min(thr, voice - 12.0)
    return db > thr, db, m


def _spans(mask, min_len=1):
    out, s = [], None
    for i, v in enumerate(mask):
        if v and s is None:
            s = i
        elif not v and s is not None:
            if i - s >= min_len:
                out.append((s, i))
            s = None
    if s is not None and len(mask) - s >= min_len:
        out.append((s, len(mask)))
    return out


def analyze(w, sr, text=''):
    """给一段参考音频做体检，返回指标字典（都带单位，方便直接打印）。

    内部先把峰值拉到 0.9 再测 VAD/频响（电平不参与这些比值），
    但 peak_dbfs/rms_dbfs 报的是**原始电平**——那正是要提醒用户的。
    """
    w = np.asarray(w, np.float32)
    peak = float(np.max(np.abs(w))) if len(w) else 0.0
    rms = float(np.sqrt(np.mean(w.astype(np.float64) ** 2))) if len(w) else 0.0
    wn = (w / peak * 0.9) if peak > 1e-9 else w

    sp, db, m = _vad(wn, sr)
    total = len(w) / sr
    speech = float(sp.sum() * 0.02) if len(sp) else 0.0
    spans = _spans(sp, min_len=2)
    longest = max((b - a for a, b in spans), default=0) * 0.02
    # 段间"真实停顿"（VAD 分段之间的空隙）。这个比"段数"可靠得多：
    # 合成音色（TTS 导出）在音节之间的能量凹陷常常只有 0.02~0.2s，
    # 会被 VAD 切得很碎，但听感上完全连续——不能当成"碎片拼接"。
    gaps = [max(0.0, (spans[k + 1][0] - spans[k][1]) * 0.02) for k in range(len(spans) - 1)]
    long_pauses = sum(1 for g in gaps if g >= 0.40)
    max_gap = max(gaps, default=0.0)
    lead = (int(np.argmax(sp)) * 0.02) if sp.any() else total
    last = ((len(sp) - int(np.argmax(sp[::-1]))) * 0.02) if sp.any() else 0.0

    # 频响：低频占比过高 + 4~8k 太少 = 闷；参考音色闷，合成也会闷
    import librosa
    S = np.abs(librosa.stft(wn, n_fft=1024, hop_length=512)) ** 2
    freqs = librosa.fft_frequencies(sr=sr, n_fft=1024)
    tot = float(S.sum()) + 1e-12
    band = lambda lo, hi: float(S[(freqs >= lo) & (freqs < hi)].sum()) / tot  # noqa: E731
    centroid = float(np.sum(freqs[:, None] * S) / tot)

    r = dict(
        total_sec=round(total, 2), speech_sec=round(speech, 2),
        speech_ratio=round(speech / total, 3) if total else 0.0,
        fragments=len(spans),
        longest_span=round(longest, 2),
        long_pauses=int(long_pauses),
        max_gap=round(float(max_gap), 2),
        peak_dbfs=round(20 * np.log10(peak + 1e-12), 1),
        rms_dbfs=round(20 * np.log10(rms + 1e-12), 1),
        lead_sec=round(lead, 2),
        tail_sec=round(max(0.0, total - last), 2),
        low_share=round(band(0, 1000), 3),
        presence_share=round(band(1000, 4000), 3),
        high_share=round(band(4000, 8000), 3),
        centroid_hz=round(centroid, 0),
    )
    n_chars = len((text or '').replace(' ', '').replace('\n', ''))
    r['chars'] = n_chars
    if speech > 0.5 and n_chars:
        r['rate'] = round(n_chars / speech, 2)
        r['expected_chars'] = int(round(speech * RATE_IDEAL))
    return r


def _repair(w, sr):
    """按体检结果修：先归一化 → 去首尾静音 → 压内部长停顿 → 限长 → 峰值归一。"""
    w = np.asarray(w, np.float32)
    pk = float(np.max(np.abs(w))) if len(w) else 0.0
    if pk > 1e-9:
        w = w / pk * 0.9            # 先拉满：VAD 是 dB 分位数，必须先有正常电平

    sp, _, m = _vad(w, sr)
    idx = np.where(sp)[0]
    if len(idx) == 0:
        raise RuntimeError('参考音频里没有检测到人声（整段几乎是静音）')
    a = max(0, int(idx[0] * m) - int(0.05 * sr))
    b = min(len(w), int((idx[-1] + 1) * m) + int(0.08 * sr))
    w = w[a:b]

    # 内部停顿：超过 MAX_GAP_SEC 的截短到 MAX_GAP_SEC，短停顿原样保留。
    # 参考音频常常是"剪出来的碎片"，不压的话模型会把那些断点当成标点，合成出来一字一顿。
    # 顺着原波形切片（保留停顿开头的自然衰减），不重叠、不插纯静音，
    # 所以听感连续的短停顿不会被拉长，也不会出现重复的音节。
    spans = _spans(_vad(w, sr)[0], min_len=1)
    max_gap = int(MAX_GAP_SEC * sr)
    pieces, cursor = [], 0
    for (_, s1), (n0, _) in zip(spans, spans[1:]):
        cut = s1 * m + max_gap
        if n0 * m > cut:
            pieces.append(w[cursor:cut])
            cursor = n0 * m
    pieces.append(w[cursor:])
    w = np.concatenate(pieces).astype(np.float32)

    if len(w) > MAX_OUT_SEC * sr:
        s = (len(w) - int(MAX_OUT_SEC * sr)) // 2
        w = w[s:s + int(MAX_OUT_SEC * sr)]
    elif len(w) < MIN_SPEECH_SEC * sr:
        raise RuntimeError(
            f'参考音频有效语音只有 {len(w) / sr:.1f}s，太短了（至少 {MIN_SPEECH_SEC}s，推荐 5~10s）')
    w = w / (np.max(np.abs(w)) + 1e-9) * 0.95
    return w


def prepare(ref_audio, ref_text='', out_dir=None, verbose=True):
    """净化参考音频并缓存。返回 (干净音频路径, 体检报告, 警告列表)。

    缓存键包含：源文件绝对路径 + 大小 + 修改时间 + 参考文本 + 算法版本。
    参考文本要参与，因为「文本/音频是否匹配」的判断依赖它。
    """
    if out_dir is None:
        out_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'work', 'ref_clean')
    os.makedirs(out_dir, exist_ok=True)
    st = os.stat(ref_audio)
    key = hashlib.md5(
        f'{os.path.abspath(ref_audio)}|{st.st_size}|{st.st_mtime_ns}|'
        f'{ref_text or ""}|v{PREP_VERSION}'.encode('utf-8')).hexdigest()[:12]
    base = os.path.splitext(os.path.basename(ref_audio))[0]
    base = ''.join(c if c.isalnum() or c in '_-' else '_' for c in base)[:24] or 'ref'
    wav_path = os.path.join(out_dir, f'{base}_{key}.wav')
    meta_path = wav_path + '.json'

    if os.path.isfile(wav_path) and os.path.isfile(meta_path):
        try:
            with open(meta_path, encoding='utf-8') as f:
                meta = json.load(f)
            report = meta['report']
            # 提示**实时重算**，不用缓存里的：这样改 config 里的提示开关、
            # 或改了判定阈值，已有的参考音频立刻生效，不会一直挂着旧文案。
            warnings = judge(report)
            if meta.get('repair_failed'):
                warnings.append(str(meta['repair_failed']))
            return wav_path, report, warnings
        except Exception:                                       # noqa: BLE001
            pass

    w = load24(ref_audio)
    report = analyze(w, SR, ref_text)
    repair_failed = ''
    fixed = None
    try:
        fixed = _repair(w, SR)
        sf.write(wav_path, fixed, SR)
    except Exception as e:                                      # noqa: BLE001
        # 修不了就原样用，但把原因说清楚（否则用户只看到"质量差"）
        wav_path = ref_audio
        repair_failed = f'参考音频未能自动净化（{e}），将直接使用原文件'
    report['prepared'] = fixed is not None
    report['prepared_sec'] = round(len(fixed) / SR, 2) if fixed is not None else None
    with open(meta_path, 'w', encoding='utf-8') as f:
        json.dump({'report': report, 'repair_failed': repair_failed}, f,
                  ensure_ascii=False, indent=1)
    warnings = judge(report)
    if repair_failed:
        warnings.append(repair_failed)

    if verbose:
        print(f'>> 参考音频体检: {report["total_sec"]}s → 语音 {report["speech_sec"]}s'
              f'（{report["fragments"]} 段）· 峰值 {report["peak_dbfs"]} dBFS · '
              f'低频 {report["low_share"] * 100:.0f}% / 齿音 {report["high_share"] * 100:.1f}%'
              + (f' · 语速 {report.get("rate")} 字/秒' if report.get('rate') else ''), flush=True)
        if report['prepared']:
            print(f'>> 已净化参考音频 → {os.path.basename(wav_path)} '
                  f'（{report["prepared_sec"]}s，电平拉满、长停顿截短）', flush=True)
        for wmsg in warnings:
            print(f'!! 参考音频提示: {wmsg}', flush=True)
    return wav_path, report, warnings


def _cfg(name, default):
    """读 config 里的开关（refprep 不硬依赖 config，便于单独测试）。"""
    try:
        import config
        return getattr(config, name, default)
    except Exception:                                            # noqa: BLE001
        return default


def judge(r):
    """把体检指标翻译成**用户能照做**的建议。

    两条"主观项"的判据（`config.REF_WARN_FRAGMENTS` / `REF_WARN_DULL`，默认开启）：

    · 碎片：只看**真实停顿**（VAD 分段之间的空隙 ≥0.4 秒）有几处。
      不能用"段数/最长连续段"来判 —— 合成音色（Azure、微软小艺等）在音节之间
      常有 0.02~0.2 秒的能量凹陷，VAD 会切出十几段，但听感完全连续，
      拿段数去判会稳定误报。
    · 偏闷：只在 4~8kHz 几乎为零（<1%，接近电话/重降噪的音源）时才提示。
      女声、轻声、近讲录音的低频占比天然偏高，阈值放宽后不再误伤。
    """
    out = []
    if r['peak_dbfs'] < -12:
        out.append(f'录音电平太低（峰值 {r["peak_dbfs"]} dBFS，正常要 > -6）。'
                   f'已自动拉满，但底噪也被一起放大；能重录就重录，'
                   f'录的时候让话筒离嘴 10~15cm、音量条到 -6~-3 dB 再停。')
    if r['speech_ratio'] < 0.60:
        out.append(f'静音占 {100 - r["speech_ratio"] * 100:.0f}%（首 {r["lead_sec"]}s / '
                   f'尾 {r["tail_sec"]}s 空白）。已自动裁掉并压缩停顿，'
                   f'但参考里最好就是一句连续的话。')
    if _cfg('REF_WARN_FRAGMENTS', True):
        lp = int(r.get('long_pauses') or 0)
        if lp >= 2:
            out.append(f'参考里有 {lp} 处长于 0.4 秒的停顿（最长 {r.get("max_gap")}s）。'
                       f'克隆会把这种断句学过去，合成容易一句一顿；'
                       f'5~8 秒一口气说完的参考更稳。')
    if r['speech_sec'] < MIN_SPEECH_SEC:
        out.append(f'有效语音只有 {r["speech_sec"]}s，太短（推荐 5~10s），音色会不稳。')
    if r['speech_sec'] > MAX_SPEECH_SEC:
        out.append(f'有效语音 {r["speech_sec"]}s，偏长。已截到 {MAX_OUT_SEC}s 以内。')
    if _cfg('REF_WARN_DULL', True) and r['high_share'] < 0.010:
        out.append(f'4~8kHz 几乎没能量（只占 {r["high_share"] * 100:.2f}%，'
                   f'频谱质心 {r["centroid_hz"]:.0f} Hz），像是电话带宽或重降噪处理过的音源。'
                   f'克隆出来的高频会同样缺失 —— 如果能接受当前音色，这条可以忽略。')
    rate = r.get('rate')
    if rate:
        if rate > RATE_HI:
            out.append(f'参考文本 {r["chars"]} 字对应 {r["speech_sec"]}s 语音 ≈ {rate} 字/秒'
                       f'（正常朗读 4~5）。文本可能比音频内容长（或这段本来就是快语速），'
                       f'模型会跟着学这个节奏。按正常语速，这段音频大约只念得下 '
                       f'{r["expected_chars"]} 字，请确认文本与音频**逐字一致**。')
        elif rate < RATE_LO:
            out.append(f'参考文本只有 {r["chars"]} 字，音频却有 {r["speech_sec"]}s 语音'
                       f'（≈{rate} 字/秒，比正常慢）。文本可能缺字，'
                       f'合成会跟着变拖沓。请把参考文本补成与音频逐字一致。')
    return out
