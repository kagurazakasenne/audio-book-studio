# -*- coding: utf-8 -*-
"""
合成引擎：Qwen3-TTS 克隆音色 → 逐章合成 → 断点续跑 → 命名规律化输出。

输出目录结构（以书名为根）:
  output/<书名>/
    _chunks/<书名>_ch<NN>_seg<NNNNN>.wav     # 段级断点缓存
    <书名>_ch<NN>_<章名>.mp3                  # 每章音频
    <书名>_全书.mp3                            # 整本合并
    <书名>_播放清单.m3u                        # 播放清单
    task_state.json                            # 断点状态（可续跑）
"""
import glob
import hashlib
import json
import math
import os
import re
import subprocess
import threading
import time

import numpy as np
import soundfile as sf
import torch

import config
import postproc
import pronounce
import refprep

# 全局单例（避免重复加载模型）
_model = None
_prompt = None
_model_key = None          # (mode, model_dir)：换了模型/音色模式就要重载
_load_lock = threading.RLock()

# 当前生效的音色配置（由 synthesize_book 设置，_gen_batch 读取）
#   clone  : {'mode':'clone', ...}                          用参考音频克隆
#   custom : {'mode':'custom','speaker':'serena','instruct':''}  用 CustomVoice 预置音色
_voice = {'mode': 'clone', 'speaker': '', 'instruct': ''}


def set_voice(voice=None):
    """设置当前音色配置（线程内单任务，用全局即可）。

    克隆模式下 speaker/instruct 没有意义，统一清空 —— 否则它们会混进段缓存指纹，
    导致"换个预置音色选项"就把克隆书的缓存全部作废。
    """
    global _voice
    if voice:
        mode = ('custom' if str(voice.get('mode') or '').lower() in
                ('custom', 'custom_voice', 'preset') else 'clone')
        _voice = {
            'mode': mode,
            'speaker': (voice.get('speaker') or '').strip() if mode == 'custom' else '',
            'instruct': (voice.get('instruct') or '').strip() if mode == 'custom' else '',
        }
    return dict(_voice)


_DTYPES = {'bf16': torch.bfloat16, 'fp16': torch.float16, 'fp32': torch.float32}


def want_codec_fp32():
    """码本解码器是否用 fp32。

    默认 'auto'：显存富余才开。实测 12G 卡 + batch=4 时 fp32 解码器会把
    torch 预留显存推到 14 GiB（溢出到共享内存 → 变慢），而收益只有约 1% 的谱指标。
    显存 >= 15 GiB 或批处理 <= 2 时才值得开。
    """
    cfg = getattr(config, 'CODEC_FP32', 'auto')
    if isinstance(cfg, bool):
        return cfg
    try:
        total = torch.cuda.get_device_properties(0).total_memory / (1024 ** 3)
    except Exception:                                              # noqa: BLE001
        return False
    return total >= 15.0 or int(getattr(config, 'BATCH_SIZE', 4)) <= 2


def reset_model():
    """卸载已加载的模型（改了精度/音色模式后调用）。"""
    global _model, _prompt, _model_key, _gate, _gate_key
    with _load_lock:
        if _model is None:
            return
        print('>> 卸载模型（参数已变更，下次生成时按新配置重载）', flush=True)
        _model = None
        _prompt = None
        _model_key = None
        _gate = None
        _gate_key = None
        try:
            import gc
            gc.collect()
            torch.cuda.empty_cache()
        except Exception:                                          # noqa: BLE001
            pass


def model_dir_for(mode):
    """按音色模式取模型目录。"""
    if mode == 'custom':
        return getattr(config, 'MODEL_DIR_CV', None)
    return getattr(config, 'MODEL_DIR', None)


def get_model(voice=None):
    global _model, _prompt, _model_key
    v = set_voice(voice)
    mode = v['mode']
    model_dir = model_dir_for(mode)
    if not model_dir or not os.path.isdir(model_dir):
        raise RuntimeError(
            '找不到 CustomVoice 模型目录：请在 models 下放入 '
            'Qwen3-TTS-12Hz-1.7B-CustomVoice（或设环境变量 AUDIOBOOK_MODEL_CV_DIR）。'
            if mode == 'custom' else
            '找不到 Base（克隆）模型目录：请在 models 下放入 Qwen3-TTS-*-Base。')
    key = (mode, os.path.abspath(model_dir))
    with _load_lock:
        if _model is not None and _model_key == key:
            return _model, _prompt
        if _model is not None:
            reset_model()
        from qwen_tts import Qwen3TTSModel
        use_cuda = torch.cuda.is_available()
        name = str(getattr(config, 'INFER_DTYPE', 'bf16')).lower()
        lm_dtype = _DTYPES.get(name, torch.bfloat16) if use_cuda else torch.float32
        print(f'>> 加载模型 [{mode}] {os.path.basename(model_dir)} '
              f'(cuda={use_cuda}, talker={name if use_cuda else "fp32"}) ...', flush=True)
        _model = Qwen3TTSModel.from_pretrained(
            model_dir,
            device_map='cuda:0' if use_cuda else 'cpu',
            dtype=lm_dtype,
            # sdpa：显存比 eager 省一半左右，速度也更快，结果不变
            attn_implementation='sdpa' if use_cuda else 'eager',
        )
        # 码本解码器按显存决定是否升到 fp32：它是"最后一道工序"，
        # bf16 下会引入可测量的量化噪声（实测两次解码残差 SNR 只有 37 dB），
        # 但 fp32 会多占约 1.3 GiB —— 12G 卡 + batch 4 下会溢出到共享内存，故用 auto。
        if use_cuda and want_codec_fp32():
            try:
                _model.model.speech_tokenizer.model.to(torch.float32)
                print('>> 码本解码器: fp32（显存富余，语言模型保持 bf16）', flush=True)
            except Exception as e:                                 # noqa: BLE001
                print(f'!! 解码器切 fp32 失败({e})，保持原精度', flush=True)
        elif use_cuda:
            print('>> 码本解码器: bf16（12G 卡 + batch 4 下开 fp32 会溢出到共享内存；'
                  '显存 >=15G 或批处理 <=2 时自动开）', flush=True)
        # 打印「实际加载的是哪个模型」——换权重后最容易踩的坑是：
        # 目录名与内容不符，而代码不会报错，只是效果不对。
        try:
            m = _model.model
            print(f'>> 模型身份: size={getattr(m, "tts_model_size", "?")} '
                  f'type={getattr(m, "tts_model_type", "?")} '
                  f'tokenizer={getattr(m, "tokenizer_type", "?")}', flush=True)
            want = 'custom_voice' if mode == 'custom' else 'base'
            got = getattr(m, 'tts_model_type', None)
            if got != want:
                print(f'!! 模型类型与音色模式不匹配（要 {want}，实际 {got}）：'
                      '克隆需要 *-Base，预置音色需要 *-CustomVoice。', flush=True)
            spk = _model.get_supported_speakers() if mode == 'custom' else None
            if spk:
                print(f'>> 可用预置音色: {", ".join(spk)}', flush=True)
        except Exception:                                          # noqa: BLE001
            pass
        # 克隆 prompt：只有 clone 模式才有意义。
        # 默认音色只在「文件存在且文本非空」时预建；发行包不带参考音频，
        # 缺省时必须放行，让用户上传的那段在 set_reference 里生效。
        if mode == 'clone' and os.path.isfile(config.DEFAULT_REF_AUDIO) \
                and (config.DEFAULT_REF_TEXT or '').strip():
            _prompt = _model.create_voice_clone_prompt(
                ref_audio=config.DEFAULT_REF_AUDIO,
                ref_text=config.DEFAULT_REF_TEXT,
                x_vector_only_mode=False,
            )
        else:
            _prompt = None
        _model_key = key
        print('>> 模型就绪', flush=True)
        return _model, _prompt


# 全新用户（发行包按版权要求不带任何参考音频/文本）第一次生成时，缺什么必须
# 用中文说清楚「下一步点哪里」，而不是让底层库抛 soundfile / 英文 ValueError。
REF_AUDIO_MISSING_MSG = (
    '还没有可用的参考音色：请先在「音色设置」里上传一段参考音频'
    '（5~10 秒、单人、干净、已剪掉静音），或把音频放到 reference_audio\\ref_tight.wav。'
)
REF_TEXT_MISSING_MSG = (
    '「参考音色对应文本」为空：请填写与参考音频逐字一致的文字'
    '（在「音色设置」文本框里填，或写进 reference_audio\\ref_text.txt）。'
)


def resolve_reference(ref_audio=None, ref_text=None):
    """解析并校验本次实际使用的参考音频/文本，返回 (绝对路径, 文本)。

    顺序：本次传入 → 默认位置（reference_audio/ref_tight.wav）。
    缺音频或文本时抛 RuntimeError，消息是可直接照做的中文操作提示。
    """
    audio = ref_audio.strip() if isinstance(ref_audio, str) else ref_audio
    if not audio or not os.path.isfile(audio):
        audio = config.DEFAULT_REF_AUDIO
    if not os.path.isfile(audio):
        raise RuntimeError(REF_AUDIO_MISSING_MSG)
    text = (ref_text or config.DEFAULT_REF_TEXT or '').strip()
    if not text:
        raise RuntimeError(REF_TEXT_MISSING_MSG)
    return os.path.abspath(audio), text


def prepare_reference(ref_audio, ref_text):
    """把参考音频净化成「适合做克隆条件」的样子，并给出体检报告。

    返回 (可用的音频路径, 报告字典, 警告列表)。任何异常都退回原文件——
    参考音频再脏也比"直接失败"好，但报告里会说明原因。
    """
    if not getattr(config, 'REF_PREP_ENABLED', True):
        return ref_audio, {}, []
    try:
        return refprep.prepare(ref_audio, ref_text)
    except Exception as e:                                         # noqa: BLE001
        print(f'!! 参考音频净化失败({e})，改用原文件', flush=True)
        return ref_audio, {}, [f'参考音频净化失败：{e}']


def set_reference(ref_audio, ref_text):
    """更换克隆参考音频（调用前需重载模型 prompt）。返回新的 prompt。"""
    global _model, _prompt
    with _load_lock:
        if _model is None:
            return _prompt
        if not (ref_text or '').strip():
            raise RuntimeError(REF_TEXT_MISSING_MSG)
        _prompt = _model.create_voice_clone_prompt(
            ref_audio=ref_audio, ref_text=ref_text, x_vector_only_mode=False)
        print('>> 参考音频已更新', flush=True)
        return _prompt


# 切分用的标点分级（SEG_VERSION 变更时必须同步 +1）
#   一级 SENT   ：句末，一定可以断
#   二级 CLAUSE ：句中停顿
#   三级 LAYOUT ：排版/分隔符 —— 有些段落（如咏唱体、机器独白）不用中文标点，
#                而用 / \ ＞ ][ —— 这类必须也能断，否则整段切不开
_SEG_SENT = '。！？；…!?;'
_SEG_CLAUSE = '，、：,'
_SEG_LAYOUT = '/\\＞><[]【】〔〕—·|'
# 行尾这些符号也算"说完了"（对白以引号收尾时，后面通常就是换行/新段落）
_SEG_END = _SEG_SENT + '”’」』）)》'
# 标题行不能以这些符号收尾：以逗号/顿号/冒号/破折号结尾的是被硬折行截断的正文，
# 不是标题（否则"……又往前举了举，"这种 23 字的半句会被当成小标题，段落被切碎）
_TITLE_TAIL = _SEG_SENT + '，、：,;—…·/\\'
# 章节标记开头的一定是标题，哪怕它带着引号收尾（`第十章　愤怒的「天使」`）
_CHAP_MARK = re.compile(
    r'^(第\s*[0-9一二三四五六七八九十百千万两]{1,8}\s*[章节回卷篇部集]'
    r'|序章|序言|楔子|引子|前言|尾声|终章|后记|番外)')
_OPEN_QUOTES = '“「『"《（('


def _is_heading_line(line):
    """像"标题/小标题"的行：短，或带章节标记，且不是对白/被折行截断的正文。

    典型：`第一章　黑衣游魂`、`第十章　愤怒的「天使」`、`## 一`。
    对白（以 `“` 开头）、正常段落（以 `。` 收尾）、折行半句（以 `，` 收尾）都不算。
    """
    s = line.strip()
    if not s or len(s) > 40:
        return False
    if _CHAP_MARK.match(s):
        return True
    if len(s) > 24 or s[:1] in _OPEN_QUOTES:
        return False
    return not s.rstrip().endswith(tuple(_TITLE_TAIL))


def _is_filler(line):
    """纯符号行（`***`、`◇◇◇`、`——`、`···`）：只是排版分隔，不能送去合成。

    但它两侧的段落仍然是两个段落，所以调用方把它当"边界"而不是正文。
    """
    return not re.search(r'[0-9A-Za-z\u4e00-\u9fff]', line)


def _is_unfinished(block):
    """这一行是被"硬折行"截断的半句：没收到句末标点，也不是"某某说："这种引语开头。

    用途：TXT/PDF 常把一段按 40~80 字硬折成几行，这种行的**下一行**必须接回来，
    否则一段会被切成几段、每段都插一次停顿。
    反面例子：`床前明月光`（短、无标点）——短行按"它自己就是一段"处理，
    所以要求长度 >= 25。标题行已单独标成 'heading'，不会走到这里。
    """
    s = block.rstrip()
    if s.endswith(tuple(_SEG_END)) or s.endswith('：'):
        return False
    return len(s) >= 25


def _blocks(text):
    """把文本切成"段落块"：**一行就是一段**（标题、对白、正文一视同仁）。

    这是切分的**唯一边界来源**：块 = 段落，后续 split_segments 只对超过
    字数上限的段落再切。这样"段间静音"才真正落在段落之间。

    三个例外（都不改变"段落"语义，只是修正脏排版）：
      · 标题行（短、无句末标点）单独成块，绝不与正文粘连
        （以前 `第一章　黑衣游魂` + 正文会粘成一句，读出来连成一片）；
      · 上一行是硬折行截断的半句 → 本行接回去（本行以引号开头时除外，那是对白新段）；
      · 纯符号行（`***`、`◇◇◇`）只当分隔，不送去合成。

    返回 [(文本, kind)]，kind 为 'heading' | 'para'（调用方据此决定能否合并）。
    """
    raw = [l.strip() for l in (text or '').replace('\r\n', '\n').replace('\r', '\n').split('\n')]
    blocks = []
    for line in raw:
        if not line:
            continue
        if _is_filler(line):
            continue                     # 排版分隔：两侧仍是两个段落
        if _is_heading_line(line):
            blocks.append((line, 'heading'))
            continue
        if (blocks and blocks[-1][1] == 'para' and _is_unfinished(blocks[-1][0])
                and line[:1] not in _OPEN_QUOTES):
            blocks[-1] = (blocks[-1][0] + line, 'para')   # 硬折行：接回上一段
            continue
        blocks.append((line, 'para'))
    return blocks


def _norm_line(line):
    """去掉行内多余空白；标题行里的全角空格当逗号用。"""
    s = re.sub(r'[ \t\u00a0]+', '', line)
    if _is_heading_line(s):
        # "第一章　黑衣游魂" → "第一章，黑衣游魂"：读出来才有层次，不会连成一片
        s = s.replace('\u3000', '，')
    return s.replace('\u3000', '')


def _hard_split(p, mx):
    """四级兜底：按字数硬切，尽量在标点后断开，避免切在词中间。"""
    out = []
    while len(p) > mx:
        cut = 0
        for i in range(mx, max(1, mx - 20), -1):
            if p[i - 1] in _SEG_SENT or p[i - 1] in _SEG_CLAUSE or p[i - 1] in _SEG_LAYOUT:
                cut = i
                break
        if not cut:
            cut = mx
        out.append(p[:cut])
        p = p[cut:]
    if p:
        out.append(p)
    return out


def _split_overlong(p, mx):
    """把一个超过 mx 的片段拆成若干 <= mx 的片段（二级→三级→四级）。"""
    out = []
    for s in re.split(r'(?<=[%s])' % re.escape(_SEG_CLAUSE), p):
        if not s:
            continue
        if len(s) <= mx:
            out.append(s)
            continue
        for t in re.split(r'(?<=[%s])' % re.escape(_SEG_LAYOUT), s):
            if not t:
                continue
            if len(t) <= mx:
                out.append(t)
            else:
                out.extend(_hard_split(t, mx))
    return out


def _drop_chunks(book_dir):
    """切分方式变了：删掉旧的段文件与全章 wav，避免新旧段混用。

    只保留 mp3（章节成品会因 done=False 而重做）之外的中间产物。
    """
    ch_dir = os.path.join(book_dir, '_chunks')
    if not os.path.isdir(ch_dir):
        return
    n = 0
    for p in glob.glob(os.path.join(ch_dir, '*.wav')):
        try:
            os.remove(p)
            n += 1
        except OSError:
            pass
    if n:
        print(f'>> 已清理 {n} 个旧段文件（切分方式已变）', flush=True)


def _pack(p, mx):
    """把一个超长段落切成 <= mx 的若干段（句末标点 → 句中停顿 → 硬切）。"""
    out, buf = [], ''
    for piece in re.split(r'(?<=[%s])' % re.escape(_SEG_SENT), p):
        if not piece:
            continue
        for q in ([piece] if len(piece) <= mx else _split_overlong(piece, mx)):
            if buf and len(buf) + len(q) <= mx:
                buf += q
            else:
                if buf:
                    out.append(buf)
                buf = q
    if buf:
        out.append(buf)
    return out


def split_segments(text, max_chars=None):
    """
    切段：**段落即段**，字数上限只用来切"超长段落"。

    规则（按优先级）：
      1. 一行 = 一段落 = 一块（见 _blocks）；标题绝不与正文粘连；
      2. 段落 <= max_chars → 原样成为一段，一个段落一次合成；
      3. 段落 >  max_chars → 只在这一段**内部**按句末标点切（_pack 兜底句中断），
         切口必然落在句子之间，不会切在词中间；
      4. 极短段落（< SHORT_PARA_MERGE 字，通常是"住手！"这类单句对白）并入
         下一段，避免为几个字单独调一次模型、单独多一个接缝。

    这样"段间静音"才真的插在段落之间：段落边界 = 接缝，段落内部不再被凭空
    切开（旧实现是"按字数凑块"，实测 74% 的停顿其实落在段落中间）。
    """
    mx = int(max_chars or config.MAX_CHARS_PER_SEG)
    short = int(getattr(config, 'SHORT_PARA_MERGE', 20))
    segs, buf = [], ''
    for body, kind in _blocks(text):
        body = _norm_line(body)
        if not body:
            continue
        if kind == 'heading' or len(body) > mx:
            if buf:
                segs.append(buf)
                buf = ''
            segs.extend(_pack(body, mx))
            continue
        if (buf and len(buf) + len(body) <= mx
                and (len(buf) < short or len(body) < short)
                # 两句都是对白（各自以引号开头）= 多半换了个人说话，别并成一段
                and not (buf[:1] in _OPEN_QUOTES and body[:1] in _OPEN_QUOTES)):
            buf += body
        else:
            if buf:
                segs.append(buf)
            buf = body
    if buf:
        segs.append(buf)
    return [s for s in segs if s.strip()]


def _clear_cache():
    torch.cuda.empty_cache()


# ============ 多音字（规则替换 / 例外保护） ============
# 端到端 TTS 没有拼音接口，改读音只能改输入文本（同音字替换）。
# 词表变了要自动重读，且它的指纹要进段缓存键（否则旧段还在用旧读音）。
_POLY = {'mtime': None, 'table': {}, 'protect': frozenset(), 'hash': 'none'}


def poly_state():
    """当前生效的规则 {词: 同音写法}、例外集合、指纹（按文件 mtime 缓存）。"""
    try:
        m = os.path.getmtime(pronounce.STORE)
    except OSError:
        m = 0
    if _POLY['mtime'] != m:
        data = pronounce.load_all()
        _POLY['table'] = pronounce.table(data['entries'])
        _POLY['protect'] = frozenset(pronounce.protect_set(data['protect']))
        _POLY['hash'] = pronounce.table_hash(_POLY['table'], _POLY['protect'])
        _POLY['mtime'] = m
        if _POLY['table'] or _POLY['protect']:
            print(f'>> 多音字: 规则 {len(_POLY["table"])} 条 · '
                  f'例外 {len(_POLY["protect"])} 条', flush=True)
    return _POLY['table'], _POLY['protect']


def prep_text(text):
    """文本预处理：规则替换 + 例外保护（两者都为空时原样返回）。"""
    t, p = poly_state()
    if (not t and not p) or not text:
        return text
    out, _ = pronounce.apply(text, t, p)
    return out


# ============ 采样参数 ============
# 库默认 temp=0.9 / top_p=1.0 / do_sample=True 是追求多样性的探索配置；
# 对"上千段都要像同一个人"的有声书是反向的（实测见 config.py 注释）。
_GEN_KEYS = (
    ('temperature', 'TEMPERATURE'),
    ('top_p', 'TOP_P'),
    ('top_k', 'TOP_K'),
    ('repetition_penalty', 'REPETITION_PENALTY'),
    ('subtalker_dosample', 'SUBTALKER_DOSAMPLE'),
    ('subtalker_temperature', 'SUBTALKER_TEMPERATURE'),
    ('subtalker_top_p', 'SUBTALKER_TOP_P'),
    ('subtalker_top_k', 'SUBTALKER_TOP_K'),
)


def _gen_kwargs():
    kw = {}
    for name, attr in _GEN_KEYS:
        v = getattr(config, attr, None)
        if v is not None:
            kw[name] = v
    return kw


def _as_f32(w):
    w = np.asarray(w, dtype=np.float32)
    return w.astype(np.float32, copy=False)


def _max_tokens_for(texts):
    """按这一批文本的长度给 max_new_tokens 兜底上限。

    为什么需要：模型偶尔会"跑飞"，一小句 26 字能生成 164 秒（2048 token 撞顶），
    质检门事后能拦下，但每条白烧 ~2 分钟。这里按"最慢语速的 3 倍"给上限：
    26 字 → 约 20 秒、130 字 → 约 97 秒；正常朗读远达不到，跑飞时能提前结束。
    """
    n = max((len(t) for t in texts), default=0)
    est = n / 4.0 * 12.5 * 3.0        # 4 字/秒 是最慢的朗读，再留 3 倍余量
    return int(min(config.MAX_NEW_TOKENS, max(384, est)))


def _gen_batch(model, prompt, texts, max_new_tokens=None):
    """一次生成一批文本，返回 (list[np.float32], sr)。

    两种音色模式共用这个入口：
      · clone  —— Base 模型 + 参考音频克隆 prompt
      · custom —— CustomVoice 模型 + 预置音色（可选风格指令）
    """
    texts = list(texts)
    mnt = max_new_tokens or _max_tokens_for(texts)
    n = len(texts)
    nsm = bool(getattr(config, 'NON_STREAMING', True))
    kw = _gen_kwargs()
    if _voice.get('mode') == 'custom':
        speaker = _voice.get('speaker') or getattr(config, 'CUSTOM_SPEAKER', 'serena')
        instruct = _voice.get('instruct') or ''
        wavs, sr = model.generate_custom_voice(
            text=texts, language=['Chinese'] * n,
            speaker=[speaker] * n,
            instruct=[instruct] * n,
            non_streaming_mode=nsm,
            max_new_tokens=mnt, **kw)
    else:
        wavs, sr = model.generate_voice_clone(
            text=texts, language=['Chinese'] * n,
            voice_clone_prompt=prompt,
            non_streaming_mode=nsm,
            max_new_tokens=mnt, **kw)
    return [_as_f32(w) for w in wavs], sr


# 预置音色的"音色锚点"：没有参考音频时，用同一音色合成一小段，
# 作为质检门（CAM++ 相似度）和候选打分的锚点。否则 custom 模式下
# 无法判断"这一段是不是跑偏了"，best-of-N 也就没法挑。
ANCHOR_TEXT = ('这是一段用来校准音色的参考录音，请保持自然、平稳的语调，'
               '不要刻意加快语速。')


def custom_anchor(model, voice=None):
    """返回（并缓存）当前预置音色的锚点 wav 路径。"""
    v = voice or _voice
    spk = (v.get('speaker') or getattr(config, 'CUSTOM_SPEAKER', 'serena')).lower()
    ins = (v.get('instruct') or '').strip()
    fp = model_fingerprint(model_dir_for('custom'))
    d = os.path.join(config.WORK_ROOT, 'ref_clean')
    os.makedirs(d, exist_ok=True)
    path = os.path.join(
        d, f'cv_{spk}_{hashlib.md5((fp + "|" + ins).encode("utf-8")).hexdigest()[:8]}.wav')
    if os.path.isfile(path):
        return path
    print(f'>> 生成预置音色锚点 [{spk}]（用于质检/打分，一次性）...', flush=True)
    wavs, sr = model.generate_custom_voice(
        text=ANCHOR_TEXT, language='Chinese', speaker=spk,
        instruct=ins, non_streaming_mode=True,
        max_new_tokens=2048, **_gen_kwargs())
    w = _polish(_as_f32(wavs[0]), sr)
    sf.write(path, w, sr)
    return path


def _gen_one(model, prompt, text, max_new_tokens=None):
    wavs, sr = _gen_batch(model, prompt, [text], max_new_tokens=max_new_tokens)
    return wavs[0], sr


# ============ 段级 / 章级后处理 ============
def _polish(w, sr):
    """段级后处理：去边静音 + 统一语音电平（见 postproc.py）。

    每段独立合成，电平天然有 ±3~6dB 抖动；不统一的话，整本书听起来"忽大忽小"，
    这比音色问题更容易被听出来。
    """
    w = _as_f32(w)
    if not getattr(config, 'LOUDNESS_NORM', True):
        return w
    try:
        return postproc.polish(
            w, sr, target_dbfs=float(getattr(config, 'TARGET_SPEECH_DBFS', -20.0)))
    except Exception as e:                                         # noqa: BLE001
        print(f'!! 段级响度归一失败({e})，保留原电平', flush=True)
        return w


def _encode_chapter(wav_path, mp3_path):
    """整章 mp3：变速（可选）→ 两遍 loudnorm 到 -18 LUFS / -1.5 dBTP → 编码。

    两遍法（先测再套）比单遍动态 loudnorm 稳得多：单遍会把段间本就一致的音量
    再压一遍，长章里会出现缓慢的"呼吸式"起伏。

    语速在**这里**做（章节级只伸缩一次，不改音高）：
      · 语速不参与段缓存指纹 → 改语速只是重新拼接/编码，不用重新生成语音；
      · 变速串在 loudnorm 前面 → 测量的是变速后的信号，增益不会算偏。
    """
    rate = float(getattr(config, 'SPEECH_RATE', 1.0) or 1.0)
    method = str(getattr(config, 'RATE_FILTER', 'atempo'))
    norm_wav = wav_path + '.norm.wav'
    used = False
    want = bool(getattr(config, 'LOUDNESS_NORM', True))
    if want:
        try:
            used = postproc.loudnorm_file(
                config.FFMPEG, wav_path, norm_wav,
                i_lufs=float(getattr(config, 'CHAPTER_LUFS', -18.0)),
                tp=float(getattr(config, 'CHAPTER_TP', -1.5)),
                rate=rate, rate_method=method)
        except Exception as e:                                     # noqa: BLE001
            print(f'!! 整章响度归一失败({e})，直接编码', flush=True)
            used = False
        if not used:
            print('!! 整章 loudnorm 未生效（ffmpeg 不支持/解析失败），直接编码', flush=True)
    src = norm_wav if used else wav_path
    # encoding/errors 必须显式给：中文路径在 ffmpeg 的 stderr 里是 UTF-8，
    # 用默认 GBK 解码会在子线程里抛 UnicodeDecodeError（且不影响返回码，极易漏掉）。
    # 编码质量用 VBR q（默认 0）：实测 q2(70kbps) 与母带 SNR 26.5dB，
    # q0(89kbps) 30.4dB，体积只 +27%。24kHz 单声道语音 q0 已经很接近透明。
    cmd = [config.FFMPEG, '-y', '-i', src]
    rf = None if used else postproc.rate_filter(rate, method)
    if rf:                         # loudnorm 没生效时，变速必须在编码这步补上
        cmd += ['-af', rf]
    cmd += ['-codec:a', 'libmp3lame',
            '-qscale:a', str(getattr(config, 'MP3_QUALITY', '0')),
            '-ar', str(config.SAMPLE_RATE), '-ac', '1', mp3_path]
    r = subprocess.run(cmd, check=False, capture_output=True, text=True,
                       stdin=subprocess.DEVNULL, encoding='utf-8', errors='replace')
    if not os.path.isfile(mp3_path):
        # 编码失败不能把章节标成"已完成"（否则界面上有文件名、点开却不存在）
        raise RuntimeError(f'ffmpeg 编码失败（退出码 {r.returncode}）：'
                           + ' '.join((r.stderr or '').split()[-8:]))
    if getattr(config, 'ARCHIVE_FLAC', False):
        try:
            cmd2 = [config.FFMPEG, '-y', '-i', src]
            if rf:
                cmd2 += ['-af', rf]
            cmd2.append(os.path.splitext(mp3_path)[0] + '.flac')
            subprocess.run(cmd2, check=False, capture_output=True, text=True,
                            stdin=subprocess.DEVNULL, encoding='utf-8', errors='replace')
        except Exception:                                          # noqa: BLE001
            pass
    try:
        if os.path.isfile(norm_wav):
            os.remove(norm_wav)
    except OSError:
        pass


# ============ 段级质检门 ============
_gate = None
_gate_key = None


def get_gate(ref_audio):
    """
    取（或构建）质检门。参考音色变了就重建。
    质检依赖 onnxruntime/CAM++；不可用时降级为"只查时长"，不影响主流程。
    """
    global _gate, _gate_key
    if not getattr(config, 'GATE_ENABLED', True):
        return None
    if _gate is not None and _gate_key == ref_audio:
        return _gate
    try:
        import quality
        _gate = quality.SegmentGate(
            ref_audio,
            sim_min=getattr(config, 'SIM_MIN', 0.62),
            win_sim_min=getattr(config, 'WIN_SIM_MIN', 0.45),
            win_rms_floor=getattr(config, 'WIN_RMS_FLOOR', 0.010),
            flatness_max=getattr(config, 'FLATNESS_MAX', 0.08),
            hf_tonality_min=getattr(config, 'HF_TONALITY_MIN', 0.04),
            hf_tonality_min_dur=getattr(config, 'HF_TONALITY_MIN_DUR', 3.0),
            sim_min_dur=getattr(config, 'SIM_MIN_DUR', 1.5),
            bad_dur=getattr(config, 'BAD_DUR', 70.0),
        )
        _gate_key = ref_audio
        print(f'>> 质检门已就绪（参考 {os.path.basename(ref_audio)}，'
              f'sim>={_gate.sim_min} 窗>={_gate.win_sim_min} '
              f'flat<={_gate.flatness_max} 电音下限>={_gate.hf_tonality_min}）',
              flush=True)
        return _gate
    except Exception as e:
        print(f'!! 质检门不可用({e})，降级为仅查时长', flush=True)
        _gate = 'disabled'
        _gate_key = ref_audio
        return None


def _gate_check(wav, sr, gate):
    """返回 (ok, reason, metrics)；gate 不可用时只查时长。"""
    dur = len(wav) / sr
    if gate in (None, 'disabled'):
        ok = dur <= getattr(config, 'BAD_DUR', 70.0)
        return ok, ('' if ok else f'超长{dur:.0f}s'), {'dur': dur}
    return gate.check(wav, sr)


# ============ 多候选打分（best-of-N 选最优） ============
def _score_candidate(m, tm, text, ok):
    """给一个候选段打分，越高越好。只用来在**同一条文本**的多个采样之间排序，
    不跨文本比较，所以分数本身没有绝对意义。

    权重来自实测（见 config.py）：声纹相似度是主项；谱平坦度/高频平坦度抓
    "噪声退化/电音"；段尾静音抓"最后一个字没念完"；时长合理性抓"赶/拖"。
    """
    s = 2.0 * float(m.get('sim') or 0.0)
    s -= 6.0 * max(0.0, float(m.get('flatness') or 0.0) - 0.020)
    hf = m.get('hf_tonality')
    if hf is not None:
        hf = float(hf)
        s -= 2.0 * max(0.0, 0.080 - hf)          # 低于 0.08 → 疑似电音
        s += 0.5 * min(1.0, max(0.0, (hf - 0.080) / 0.120))
    s += 0.8 * min(1.0, float(tm['tail_sil']) / 0.18)
    s -= 3.0 * max(0.0, float(tm['last_rms']) - 0.035)
    n = max(1, len(text))
    exp = n / 4.8                                # 有声书正常约 4.8 字/秒（含停顿）
    dur = float(m.get('dur') or exp)
    s -= 0.7 * abs(math.log(max(dur, 0.2) / exp))
    if not ok:
        s -= 1.2
    return s


def _evaluate(w, sr, text, gate, note=''):
    ok, why, m = _gate_check(w, sr, gate)
    tm = _tail_metrics(w, sr)
    return dict(w=w, sr=sr, ok=ok, why=why, m=m, tm=tm, note=note,
                score=_score_candidate(m, tm, text, ok))


def _pick_best(evals):
    """返回 (选中项, 是否所有候选都不合格)。"""
    if not evals:
        return None, True
    best = max(evals, key=lambda e: e['score'])
    return best, all(not e['ok'] for e in evals)


# ============ 段尾完整性（修“最后一个字没念完就接下一段”） ============
def _tail_metrics(wav, sr):
    """
    段尾指标：
      tail_sil —— 最后一个有声采样到段尾的静音时长（秒）
      last_rms —— 最后 0.2s 的 RMS
      score    —— 越大越像自然收尾（尾巴越长越好，收尾能量越低越好）
    """
    w = np.asarray(wav, dtype=np.float32)
    if len(w) == 0:
        return {'tail_sil': 0.0, 'last_rms': 0.0, 'score': -1.0}
    peak = float(np.max(np.abs(w)))
    th = max(0.004, 0.02 * peak)
    nz = np.where(np.abs(w) > th)[0]
    tail = (len(w) - nz[-1]) / sr if len(nz) else len(w) / sr
    n = min(len(w), int(0.2 * sr))
    rms = float(np.sqrt(np.mean(w[-n:].astype(np.float64) ** 2))) if n else 0.0
    return {'tail_sil': float(tail), 'last_rms': rms,
            'score': float(tail - 2.0 * rms)}


def _tail_bad(tm):
    """疑似“最后一个字没念完”：尾巴几乎没有静音，但收尾还有能量。"""
    if not getattr(config, 'TAIL_GUARD_ENABLED', True):
        return False
    return (tm['tail_sil'] < getattr(config, 'TAIL_MIN_SIL', 0.06)
            and tm['last_rms'] > getattr(config, 'TAIL_MAX_RMS', 0.04))


def _retry_tail(model, prompt, texts, sel, pending, gate):
    """
    对疑似截断的段做批内多采样重生成。

    GPU 逐段生成约 100s/段，而 batch=8 约 8s/段；所以这里把待重试段循环填满
    一个 batch（只有 1 段要修时就是同一段生成 8 个不同采样），再从中选最优。
    返回仍疑似截断的段号列表。
    """
    bs = max(1, int(getattr(config, 'BATCH_SIZE', 4)))
    still = []
    for start in range(0, len(pending), bs):
        group = pending[start:start + bs]
        times = max(1, (bs + len(group) - 1) // len(group))
        slots = (group * times)[:bs]
        rtexts = [texts[k] for k in slots]
        try:
            rwavs, rsr = _gen_batch(model, prompt, rtexts)
        except Exception as e:                                     # noqa: BLE001
            print(f'   段尾重试失败: {e}', flush=True)
            _clear_cache()
            still.extend(group)
            continue
        for j, k in enumerate(slots):
            w = _as_f32(rwavs[j])
            ok, why, m = _gate_check(w, rsr, gate)
            tm = _tail_metrics(w, rsr)
            cur = sel[k]
            better = ((ok and not cur['ok'])
                      or (ok == cur['ok'] and tm['score'] > cur['tm']['score']))
            if better:
                cur.update(w=w, sr=rsr, ok=ok, why=why, m=m, tm=tm)
        for k in group:
            if _tail_bad(sel[k]['tm']):
                still.append(k)
    return still


# ============ 段级生成（带质检门） ============
def _gen_guarded_v2(model, prompt, seg, gate, verbose=True):
    """
    生成单段并过质检门。
    策略：最多 GATE_MAX_ATTEMPTS 次；全不达标时取其中最好的一次（按 相似度/平坦度 综合），
    再退化为按标点拆小重生成。返回 (wav, sr, note)。
    """
    attempts = getattr(config, 'GATE_MAX_ATTEMPTS', 3)
    best = None          # (score, wav, sr, metrics)
    for k in range(attempts):
        try:
            w, sr = _gen_one(model, prompt, seg)
        except Exception as e:
            if verbose:
                print(f'      gen异常: {e}', flush=True)
            _clear_cache()
            continue
        ok, why, m = _gate_check(w, sr, gate)
        if ok:
            return w, sr, 'ok' if k == 0 else f'ok(第{k+1}次)'
        # 打分：相似度优先，其次平坦度
        score = m.get('sim', 0.0) - 5.0 * max(0.0, m.get('flatness', 0.0) - 0.05)
        if m.get('dur', 0) > getattr(config, 'BAD_DUR', 70.0):
            score -= 1.0
        if verbose:
            print(f'      第{k+1}次不合格 [{why}] sim={m.get("sim", 0):.3f} '
                  f'flat={m.get("flatness", 0):.3f}', flush=True)
        if best is None or score > best[0]:
            best = (score, w, sr, m)
        _clear_cache()

    # 拆小重试（长段更易跑偏）
    pieces = [p for p in re.split(r'(?<=[，、；])', seg) if p.strip()]
    if len(pieces) > 1 and len(seg) > 40:
        outs, ok_all = [], True
        for piece in pieces:
            pw, psr, got = None, None, False
            for _ in range(2):
                try:
                    pw, psr = _gen_one(model, prompt, piece)
                except Exception:
                    _clear_cache()
                    continue
                pok, _, _ = _gate_check(pw, psr, gate)
                if pok:
                    got = True
                    break
                _clear_cache()
                pw = None
            if not got or pw is None:
                ok_all = False
                break
            outs.append(pw)
        if ok_all and outs:
            sil = np.zeros(int(config.SAMPLE_RATE * 0.15), dtype=np.float32)
            parts = []
            for k, p in enumerate(outs):
                parts.append(p)
                if k < len(outs) - 1:
                    parts.append(sil)
            return np.concatenate(parts), config.SAMPLE_RATE, '拆段通过'

    if best is not None:
        return best[1], best[2], '保留最好一次(仍不合格)'
    return None, None, '失败'


# ============ 任务状态 ============
def new_state(book_name, chapters, collection=''):
    return {
        "book": book_name,
        "collection": collection,
        "created": time.strftime('%Y-%m-%d %H:%M:%S'),
        "config": {   # 生成配置（保存后书库可完整恢复）
            "ref_audio": config.DEFAULT_REF_AUDIO,
            "ref_text": config.DEFAULT_REF_TEXT,
            "max_chars": config.MAX_CHARS_PER_SEG,
            "batch_size": config.BATCH_SIZE,
        },
        "chapters": [
            {"index": c["index"], "title": c["title"], "chars": len(c["text"].replace('\n', '')),
             "segs_total": len(split_segments(prep_text(c["text"]))), "done": False}
            for c in chapters
        ],
        "ref_audio": os.path.basename(config.DEFAULT_REF_AUDIO),
        "status": "running",
    }


def state_path(book_dir):
    return os.path.join(book_dir, 'task_state.json')


def chapters_path(book_dir):
    return os.path.join(book_dir, '_chapters.json')


def save_chapters(book_dir, chapters):
    """持久化章节快照，供断点续跑时恢复文本（无需重新解析源文件）。"""
    with open(chapters_path(book_dir), 'w', encoding='utf-8') as f:
        json.dump(chapters, f, ensure_ascii=False)


def load_chapters(book_dir):
    """从章节快照恢复 chapters（含 text）。"""
    p = chapters_path(book_dir)
    if os.path.exists(p):
        with open(p, encoding='utf-8') as f:
            return json.load(f)
    return None


def save_state(book_dir, st):
    with open(state_path(book_dir), 'w', encoding='utf-8') as f:
        json.dump(st, f, ensure_ascii=False, indent=1)


def load_state(book_dir):
    p = state_path(book_dir)
    if os.path.exists(p):
        with open(p, encoding='utf-8') as f:
            return json.load(f)
    return None


def safe_name(s):
    s = re.sub(r'[\\/:*?"<>|\r\n\t]', '_', s)
    s = re.sub(r'\s+', ' ', s).strip()
    return s[:60] or '章'


def model_fingerprint(model_dir=None):
    """模型权重指纹：换模型必须让段缓存失效。

    旧实现把 0.6B 换成 1.7B 后 chunk 指纹不变 → 旧段被静默复用，
    一本书里前半是 0.6B、后半是 1.7B，听感就是"同一本书换了好几个人"。
    """
    p = model_dir or config.MODEL_DIR
    parts = []
    for rel in ('config.json', 'model.safetensors', 'generation_config.json'):
        try:
            parts.append(f'{rel}:{os.path.getsize(os.path.join(p, rel))}')
        except OSError:
            parts.append(f'{rel}:-')
    try:
        with open(os.path.join(p, 'config.json'), encoding='utf-8') as f:
            c = json.load(f)
        parts.append(f"{c.get('tts_model_size')}:{c.get('tts_model_type')}")
    except Exception:                                              # noqa: BLE001
        pass
    return hashlib.md5('|'.join(parts).encode('utf-8')).hexdigest()[:8]


def chunk_cache_key(ref_audio, prepared_ref=None, voice=None):
    """
    chunk 缓存的"指纹"：任何影响「文本 → 音频」对应关系的参数变了，旧段就不能复用。

    为什么必须要有它：段级缓存是按「段号」命名的。若分段长度从 205 字改成 105 字，
    同一段号对应的文本完全不同 —— 直接复用旧段会拿 A 的音频配 B 的文本。
    参考音色、采样参数、**模型权重**、**音色模式/预置音色**变化同理。

    返回一个可读的短标识，形如 c105_reftight_a1b2c3。
    """
    v = voice or _voice
    custom = v.get('mode') == 'custom'
    src = None if custom else (prepared_ref or ref_audio)
    try:
        size = os.path.getsize(src) if src and os.path.exists(src) else 0
    except OSError:
        size = 0
    base = ('custom_' + (v.get('speaker') or getattr(config, 'CUSTOM_SPEAKER', 'x'))) \
        if custom else (os.path.splitext(os.path.basename(ref_audio or ''))[0] or 'noref')
    parts = [
        f'chars={config.MAX_CHARS_PER_SEG}',
        f'segv={getattr(config, "SEG_VERSION", 1)}',   # 切分算法版本（算法改了必须变）
        f'voice={v.get("mode")}:{v.get("speaker")}:{v.get("instruct")}',
        f'ref={base}:{size}',
        f'refprep={getattr(refprep, "PREP_VERSION", 0) if (not custom and getattr(config, "REF_PREP_ENABLED", True)) else 0}',
        f'model={model_fingerprint(model_dir_for("custom" if custom else "clone"))}',
        f'temp={getattr(config, "TEMPERATURE", None)}',
        f'topp={getattr(config, "TOP_P", None)}',
        f'topk={getattr(config, "TOP_K", None)}',
        f'rep={getattr(config, "REPETITION_PENALTY", None)}',
        f'sub={getattr(config, "SUBTALKER_TEMPERATURE", None)}/'
        f'{getattr(config, "SUBTALKER_TOP_P", None)}/'
        f'{getattr(config, "SUBTALKER_TOP_K", None)}',
        f'nsm={int(bool(getattr(config, "NON_STREAMING", True)))}',
        f'poly={poly_state() and _POLY["hash"] or "none"}',   # 词表变了要重做
        f'maxnew={config.MAX_NEW_TOKENS}',
        # 以下几项同样改变段音频，但只在**偏离默认值**时进指纹：
        # 精度、段级电平处理在段落盘之前发生，改了就必须重做；
        # 默认设置下不进指纹，已有的段缓存照常复用。
        *([] if getattr(config, 'INFER_DTYPE', 'bf16') == 'bf16' else [f'dtype={config.INFER_DTYPE}']),
        *([] if _codec_mode() == 'auto' else [f'codec={_codec_mode()}']),
        *([] if getattr(config, 'LOUDNESS_NORM', True) else ['polish=off']),
        *([] if float(getattr(config, 'TARGET_SPEECH_DBFS', -20.0)) == -20.0
          else [f'tdbfs={getattr(config, "TARGET_SPEECH_DBFS")}']),
    ]
    h = hashlib.md5('|'.join(parts).encode('utf-8')).hexdigest()[:6]
    safe_ref = re.sub(r'[^0-9A-Za-z_]', '', base)[:16] or 'noref'
    return f'c{config.MAX_CHARS_PER_SEG}_{safe_ref}_{h}'


def _codec_mode():
    """解码器精度三态：auto / on / off。"""
    v = getattr(config, 'CODEC_FP32', 'auto')
    return v if isinstance(v, str) and v else ('on' if v else 'off')


# 拼接/编码参数：只决定"段 → 章节/全书"这一步，不参与段指纹。
# 改了它们不用重新合成，用缓存段重新拼接即可（快，不占显存）。
ASM_KEYS = (('SPEECH_RATE', 1.0), ('RATE_FILTER', 'atempo'), ('SEG_SILENCE_SEC', 0.45),
            ('LOUDNESS_NORM', True), ('CHAPTER_LUFS', -18.0), ('CHAPTER_TP', -1.5),
            ('MP3_QUALITY', '0'), ('ARCHIVE_FLAC', False))


def assembly_sig():
    """拼接/编码参数的签名；与书里记录的不一致 → 章节需要重新拼接。"""
    return hashlib.md5('|'.join(
        f'{k}={getattr(config, k, d)}' for k, d in ASM_KEYS).encode('utf-8')).hexdigest()[:8]


def assembly_stale(st):
    """这本书的拼接参数与当前设置是否不一致。

    新版书里记的是 assembly_sig；旧版书只记了语速（speech_rate），退回只比语速。
    """
    cfg = st.get('config') or {}
    sig = cfg.get('asm_sig')
    if sig:
        return sig != assembly_sig()
    old = cfg.get('speech_rate')
    try:
        return (old is not None
                and abs(float(old) - float(getattr(config, 'SPEECH_RATE', 1.0) or 1.0)) > 1e-6)
    except (TypeError, ValueError):
        return False


# ============ 试听：用当前音色与参数合一句 ============
PREVIEW_DIR = os.path.join(config.WORK_ROOT, 'preview')
PREVIEW_MAX_SEGS = 2       # 最多两句（试听要快，不等人）


def _prune_previews(keep=20):
    """试听文件留最近 keep 个就够，别一直堆在 work/preview 里。"""
    try:
        files = sorted(glob.glob(os.path.join(PREVIEW_DIR, 'pv_*')),
                       key=os.path.getmtime, reverse=True)
        for p in files[keep:]:
            os.remove(p)
    except OSError:
        pass


def synth_preview(text, ref_audio=None, ref_text=None, voice=None):
    """用当前音色和参数合一句，给「调完参数听一下」用。

    走的是和正式生成**同一条链**：参考音频净化 → 同样的采样参数 → 段级电平归一
    → 段间静音 → 语速 → 整段响度归一 → mp3 编码。所以耳朵听到的就是成品的样子。

    只有两点不同，都是为了快：只采样一次（不多候选）、不过质检门
    ——「这个音色/这组参数对不对」听一句就有结论。
    同样的句子 + 同样的参数会直接复用上次的结果（cached=True）。

    返回 {'mp3': 路径, 'sig': 指纹, 'cached': bool, 'text': 实际朗读的文本}
    """
    raw = (text or '').strip()
    if not raw:
        raise ValueError('先输入一句要试听的话')
    segs = split_segments(prep_text(raw))[:PREVIEW_MAX_SEGS]
    if not segs:
        raise ValueError('这句话里没有能读出来的内容')

    v = set_voice(voice)
    custom = v.get('mode') == 'custom'
    if custom:
        eff_ref, eff_text, prep_ref = '', '', ''
    else:
        eff_ref, eff_text = resolve_reference(ref_audio, ref_text)
        # 和正式生成共用净化缓存：调参阶段反复试听不会每次都重跑净化
        prep_ref, _rep, _warn = prepare_reference(eff_ref, eff_text)

    sig = hashlib.md5('|'.join(
        ['v1', chunk_cache_key(eff_ref, prep_ref, v), assembly_sig(), '|'.join(segs)]
    ).encode('utf-8')).hexdigest()[:10]
    os.makedirs(PREVIEW_DIR, exist_ok=True)
    mp3 = os.path.join(PREVIEW_DIR, f'pv_{sig}.mp3')
    if os.path.isfile(mp3) and os.path.getsize(mp3) > 2048:
        return {'mp3': mp3, 'sig': sig, 'cached': True, 'text': ' '.join(segs)}

    model, _unused = get_model(v)
    prompt = None if custom else set_reference(prep_ref, eff_text)

    wavs, sr = [], config.SAMPLE_RATE
    for seg in segs:
        w, sr = _gen_one(model, prompt, seg)
        wavs.append(_polish(w, sr))
    full = postproc.join(wavs, sr, gap_sec=config.SEG_SILENCE_SEC)

    wav = mp3 + '.wav'
    sf.write(wav, full, sr)
    try:
        _encode_chapter(wav, mp3)       # 语速 + loudnorm + mp3 编码，与正式生成一致
    finally:
        for p in (wav, wav + '.norm.wav'):
            try:
                os.remove(p)
            except OSError:
                pass
    _prune_previews()
    return {'mp3': mp3, 'sig': sig, 'cached': False, 'text': ' '.join(segs)}


# ============ 合成一本书 ============
def synthesize_book(book_dir, chapters, ref_audio=None, ref_text=None,
                    stop_event=None, progress_cb=None, collection='', book_title=None,
                    voice=None):
    """
    逐章合成。断点续跑：已有 chunk / 已完成的章自动跳过。

    voice: 音色配置 {'mode':'clone'|'custom','speaker':..,'instruct':..}
           不传则用本书记录的配置，再退回 config 默认值。
    collection/book_title: 合集名与分册名（用于文件名前缀与状态记录）。
    stop_event: threading.Event，置位则安全停止（保留进度）。
    progress_cb: 可选回调 (chapter_idx, seg_done, seg_total, audio_sec)。
    返回 (book_mp3_path, state)。
    """
    os.makedirs(os.path.join(book_dir, '_chunks'), exist_ok=True)
    book_name = book_title or os.path.basename(book_dir)
    save_chapters(book_dir, chapters)  # 持久化章节快照（断点续跑用）
    st = load_state(book_dir)
    if st is None:
        st = new_state(book_name, chapters, collection=collection)
    else:
        # 恢复：更新 chapters 文本（保留已完成的 mp3 记录）
        old_ch = {c['index']: c for c in st['chapters']}
        st['chapters'] = [
            {"index": c["index"], "title": c["title"], "chars": len(c["text"].replace('\n', '')),
             "segs_total": len(split_segments(prep_text(c["text"]))),
             "done": old_ch.get(c["index"], {}).get('done', False),
             "mp3": old_ch.get(c["index"], {}).get('mp3')}
            for c in chapters
        ]
        if collection:
            st['collection'] = collection
    st['book'] = book_name
    st.setdefault('config', {})
    cfg = st.get('config', {})

    # ---- 音色模式：本次传入 → 本书保存的 → 全局默认 ----
    v_in = dict(cfg.get('voice') or {})
    if voice:
        v_in.update({k: v for k, v in voice.items() if v is not None})
    v_in.setdefault('mode', getattr(config, 'VOICE_MODE', 'clone'))
    v_in.setdefault('speaker', getattr(config, 'CUSTOM_SPEAKER', 'serena'))
    v_in.setdefault('instruct', getattr(config, 'CUSTOM_INSTRUCT', ''))
    cur_voice = set_voice(v_in)
    st['config']['voice'] = cur_voice
    custom = cur_voice['mode'] == 'custom'

    # ---- 参考音频：只有克隆模式需要（缺失时给出可操作的中文提示）----
    if custom:
        eff_ref, eff_text = '', ''
        prep_ref, ref_report, ref_warn = '', {}, []
    else:
        eff_ref, eff_text = resolve_reference(ref_audio or cfg.get('ref_audio'),
                                              ref_text or cfg.get('ref_text'))
        # 参考音频净化（refprep）：先把条件修干净，再做克隆 prompt
        prep_ref, ref_report, ref_warn = prepare_reference(eff_ref, eff_text)
    st['config']['ref_audio'] = eff_ref
    st['config']['ref_text'] = eff_text
    if ref_report:
        st['config']['ref_report'] = ref_report
        st['config']['ref_warnings'] = list(ref_warn)
        st['config']['ref_audio_prepared'] = prep_ref

    # ---- chunk 缓存指纹：参数变了就绝不复用旧段（防止段号错位）----
    cur_key = chunk_cache_key(eff_ref, prep_ref, cur_voice)
    old_key = cfg.get('chunk_key')
    # 段"内容"指纹：同样的文字/音色/参数以外，还取决于**怎么切**
    # （每段字数、切分算法版本）。只有这个也一致，段号才对得上。
    # 以前只看 chunk_key，切分一变（段数 32 → 251）旧文件 seg00000… 就会被
    # 当成新段 0… 复用 → 前一半旧切分、后一半新切分。
    split_sig = (f'c{int(config.MAX_CHARS_PER_SEG)}/v{int(getattr(config, "SEG_VERSION", 1))}')
    old_split = cfg.get('split_sig')
    reuse_chunks = (old_key == cur_key and old_split == split_sig)
    if old_split is not None and old_split != split_sig:
        print(f'!! 切分方式变化 {old_split} -> {split_sig}：旧段作废（段号已不对应），'
              f'将按新切分整章重做', flush=True)
        _drop_chunks(book_dir)
    if old_key is not None and not (old_key == cur_key and old_split == split_sig):
        print(f'!! 段缓存指纹变化 {old_key} -> {cur_key}：模型/参考音色/采样参数已变更，'
              f'旧段不再复用，将整章重新生成', flush=True)
        # 关键：指纹变了，已经"完成"的章节也要重做。否则旧 mp3 会被原样跳过，
        # 用户改了参数却听到一模一样的老音频（换模型后最容易踩这个坑）。
        for c in st['chapters']:
            c['done'] = False
            c.pop('mp3', None)
        st.pop('full_mp3', None)
    # ---- 拼接/编码参数：不参与段指纹，但改了必须用缓存段重新拼接章节 ----
    #（首次运行的旧版书还没有 asm_sig：之后一律记上，再改任何拼接参数都能识别）
    new_asm = assembly_sig()
    if assembly_stale(st):
        print('!! 语速 / 段间静音 / 响度 / 音质设置有变化：段不用重新合成，'
              f'章节会用缓存段重新拼接编码（快，不占显存）', flush=True)
        for c in st['chapters']:
            c['done'] = False
            c.pop('mp3', None)
        st.pop('full_mp3', None)

    st['config']['split_sig'] = split_sig
    st['config'].update(chunk_key=cur_key,
                        max_chars=config.MAX_CHARS_PER_SEG,
                        batch_size=config.BATCH_SIZE,
                        best_of=int(getattr(config, 'BEST_OF', 1)),
                        speech_rate=float(getattr(config, 'SPEECH_RATE', 1.0) or 1.0),
                        asm_sig=new_asm)
    st['status'] = 'running'
    save_state(book_dir, st)

    print(f'>> 生成配置: 分段≤{config.MAX_CHARS_PER_SEG}字 · 段间静音{config.SEG_SILENCE_SEC}s · '
          f'temp={getattr(config, "TEMPERATURE", None)}/top_p={getattr(config, "TOP_P", None)}/'
          f'top_k={getattr(config, "TOP_K", None)}/rep={getattr(config, "REPETITION_PENALTY", None)} · '
          f'子码本{getattr(config, "SUBTALKER_TEMPERATURE", None)}/'
          f'{getattr(config, "SUBTALKER_TOP_P", None)}/{getattr(config, "SUBTALKER_TOP_K", None)} · '
          f'{"非流式" if getattr(config, "NON_STREAMING", True) else "流式"} · '
          f'每段{int(getattr(config, "BEST_OF", 1))}候选 · max_new={config.MAX_NEW_TOKENS} · '
          f'语速={float(getattr(config, "SPEECH_RATE", 1.0) or 1.0):.2f}x · '
          f'音色={"预置[" + cur_voice["speaker"] + "]" if custom else os.path.basename(prep_ref)}'
          f'{" · 指令=" + cur_voice["instruct"] if custom and cur_voice["instruct"] else ""} · '
          f'段缓存指纹={cur_key}'
          f'{"（复用旧段）" if reuse_chunks else "（不复用旧段）"}', flush=True)

    # 模型按需加载：如果所有段都在缓存里（比如只改了语速），就不该白等一次模型加载
    model, prompt, gate = None, None, None

    def _ensure_model():
        nonlocal model, prompt, gate
        if model is not None:
            return
        model, _p = get_model(cur_voice)
        if custom:
            # 预置音色：用同音色合成一小段当质检/打分锚点（一次性，之后缓存）
            anchor = custom_anchor(model, cur_voice)
            st['config']['anchor_audio'] = anchor
            prompt = None
        else:
            # 用本次实际生效的参考音色重建 prompt（全新用户走的就是自己上传的那段）
            prompt = set_reference(prep_ref, eff_text)
            anchor = prep_ref
        # 质检门以实际使用的音色为锚点
        gate = get_gate(anchor)

    total_audio = 0.0
    gate_stats = {'checked': 0, 'regen': 0, 'worst_sim': 9.0}
    tail_stats = {'flagged': 0, 'fixed': 0, 'left': 0}
    poly_hits = {}
    poly_protected = {}
    for ci, ch in enumerate(chapters):
        if stop_event is not None and stop_event.is_set():
            st['status'] = 'paused'
            save_state(book_dir, st)
            break
        # 文本预处理：规则替换 / 例外保护，必须在切段之前
        _pt, _pp = poly_state()
        if _pt or _pp:
            ch_text, _hits = pronounce.apply(ch['text'], _pt, _pp, poly_hits,
                                             poly_protected)
        else:
            ch_text, _hits = ch['text'], 0
        # 断点优化：该章已完成且有 mp3，直接跳过
        n_seg = len(split_segments(ch_text))
        if (st['chapters'][ci].get('done') and st['chapters'][ci].get('mp3')
                and os.path.exists(os.path.join(book_dir, st['chapters'][ci]['mp3']))):
            print(f'> 跳过已完成的章节 {ci+1} ({ch["title"]})', flush=True)
            if progress_cb:
                progress_cb(ch['index'], n_seg, n_seg, 0.0)
            continue
        segs = split_segments(ch_text)
        ch_dir = os.path.join(book_dir, '_chunks')
        prefix = f"{safe_name(st['book'])}_ch{ch['index']:02d}"

        # 已有段（仅在 chunk 指纹一致时才复用，否则会段号错位）
        ch_wavs = {}
        existing = {}
        if reuse_chunks:
            existing = {int(os.path.basename(p).split('_seg')[1].split('.')[0]):
                        p for p in glob.glob(os.path.join(ch_dir, f'{prefix}_seg*.wav'))}
        pending = []
        for si, seg in enumerate(segs):
            if si in existing:
                try:
                    w, _ = sf.read(existing[si])
                    ch_wavs[si] = w
                    continue
                except Exception:
                    pass
            pending.append((si, seg))

        if progress_cb:
            progress_cb(ch['index'], len(ch_wavs), len(segs), 0.0)
        # 只有真要生成时才加载模型（只改语速时全部命中缓存，不必白等）
        if pending:
            _ensure_model()
        # 分批生成
        for b in range(0, len(pending), config.BATCH_SIZE):
            if stop_event is not None and stop_event.is_set():
                st['status'] = 'paused'
                save_state(book_dir, st)
                return None, st
            batch = pending[b:b + config.BATCH_SIZE]
            idxs = [x[0] for x in batch]
            texts = [x[1] for x in batch]
            try:
                # ---- best-of-N：同一批文本生成 N 次，每段自选最优 ----
                # 单段失败是长尾问题：偶尔会糊、会换人、会在最后一个字前提前 EOS。
                # 与其"事后重生成"（只在那段不合格时补救），不如一开始就多采几个样本，
                # 用客观分挑最好的那个——成本是 N 倍算力，收益是最差段的那条尾巴。
                ntry = max(1, int(getattr(config, 'BEST_OF', 1)))
                cand = [[] for _ in idxs]
                for r in range(ntry):
                    wavs, sr = _gen_batch(model, prompt, texts)
                    for off, w in enumerate(wavs):
                        cand[off].append(_evaluate(w, sr, texts[off], gate,
                                                   note='' if r == 0 else f'候选{r + 1}'))
                sel = []
                for off, i in enumerate(idxs):
                    best, all_bad = _pick_best(cand[off])
                    if ntry > 1:
                        sims = [c['m'].get('sim', 0) for c in cand[off]]
                        print(f'   seg{i} 候选{ntry}个: sim '
                              f'{min(sims):.3f}~{max(sims):.3f} → 选中 {best["score"]:.2f}',
                              flush=True)
                    if all_bad:
                        print(f'   seg{i} 全部候选不合格 [{best["why"]}] → 重生成', flush=True)
                        wg, srg, note = _gen_guarded_v2(model, prompt, texts[off], gate)
                        if wg is not None:
                            ev = _evaluate(wg, srg, texts[off], gate, note=note)
                            if ev['score'] >= best['score']:
                                best = ev
                                print(f'   seg{i} 重生成结果: {note}', flush=True)
                        gate_stats['regen'] += 1
                    gate_stats['checked'] += 1
                    if best['m'].get('sim') is not None and best['m']['sim'] < gate_stats.get('worst_sim', 9):
                        gate_stats['worst_sim'] = best['m']['sim']
                    sel.append(best)

                # ---- 段尾保护：疑似“最后一个字没念完”的段，批内多采样重试 ----
                if getattr(config, 'TAIL_GUARD_ENABLED', True):
                    bad0 = [k for k, s in enumerate(sel) if _tail_bad(s['tm'])]
                    if bad0:
                        rounds = int(getattr(config, 'TAIL_RETRY_ROUNDS', 2))
                        pend = list(bad0)
                        for r in range(rounds):
                            if not pend or (stop_event is not None and stop_event.is_set()):
                                break
                            print(f'   段尾保护: 第{r + 1}轮重生成 {len(pend)} 段'
                                  f'（批内多采样）', flush=True)
                            pend = _retry_tail(model, prompt, texts, sel, pend, gate)
                        left = sum(1 for k in bad0 if _tail_bad(sel[k]['tm']))
                        tail_stats['flagged'] += len(bad0)
                        tail_stats['fixed'] += len(bad0) - left
                        tail_stats['left'] += left
                        print(f'   段尾保护: 命中 {len(bad0)} 段，修复 '
                              f'{len(bad0) - left}，仍可疑 {left}', flush=True)

                for off, s in enumerate(sel):
                    i = idxs[off]
                    w = _polish(s['w'], s['sr'])
                    path = os.path.join(ch_dir, f'{prefix}_seg{i:05d}.wav')
                    sf.write(path, w, s['sr'])
                    ch_wavs[i] = w
                    total_audio += len(w) / s['sr']
            except Exception as e:
                print(f'   batch {idxs} 失败: {e}，单段重试', flush=True)
                _clear_cache()
                for i, seg in batch:
                    wg, srg, note = _gen_guarded_v2(model, prompt, seg, gate)
                    if wg is None:
                        continue
                    if note != 'ok':
                        print(f'   seg{i} {note}', flush=True)
                    wg = _polish(wg, srg)
                    path = os.path.join(ch_dir, f'{prefix}_seg{i:05d}.wav')
                    sf.write(path, wg, srg)
                    ch_wavs[i] = wg
                    total_audio += len(wg) / srg
                    gate_stats['regen'] += 1
            if progress_cb:
                progress_cb(ch['index'], len(ch_wavs), len(segs), total_audio)
            save_state(book_dir, st)

        # 完成该章：拼接 → mp3
        if len(ch_wavs) >= len(segs):
            order = sorted(ch_wavs.keys())
            parts = [ch_wavs[i] for i in order]
            # 接缝统一用「段间静音」；句内/标点停顿由模型自己决定，不再逐标点插值
            full = postproc.join(parts, config.SAMPLE_RATE, gap_sec=config.SEG_SILENCE_SEC)
            wav_path = os.path.join(book_dir, f"{prefix}_全章.wav")
            mp3_path = os.path.join(book_dir, f"{prefix}_{safe_name(ch['title'])}.mp3")
            sf.write(wav_path, full, config.SAMPLE_RATE)
            _encode_chapter(wav_path, mp3_path)
            try:
                os.remove(wav_path)
            except OSError:
                pass
            st['chapters'][ci]['done'] = True
            st['chapters'][ci]['mp3'] = os.path.basename(mp3_path)
            save_state(book_dir, st)
            print(f'>> 完成 {os.path.basename(mp3_path)} ({len(full)/config.SAMPLE_RATE/60:.1f} 分钟)', flush=True)

    if tail_stats['flagged']:
        print(f'>> 段尾保护累计: 命中 {tail_stats["flagged"]}，修复 {tail_stats["fixed"]}，'
              f'仍可疑 {tail_stats["left"]}', flush=True)
    if gate_stats['checked']:
        worst = gate_stats['worst_sim']
        print(f'>> 质检汇总: 检查 {gate_stats["checked"]} 段，重生成 {gate_stats["regen"]} 段，'
              f'最低相似度 {"-" if worst > 8 else f"{worst:.3f}"}', flush=True)
    if poly_hits or poly_protected:
        bits = []
        if poly_hits:
            top = sorted(poly_hits.items(), key=lambda kv: -kv[1])[:5]
            bits.append(f'规则替换 {sum(poly_hits.values())} 处 / {len(poly_hits)} 个词'
                        f'（{", ".join(f"{k}×{v}" for k, v in top)}）')
        if poly_protected:
            bits.append(f'例外保护 {sum(poly_protected.values())} 处')
        print('>> 多音字: ' + ' · '.join(bits), flush=True)

    # 全部完成 → 合并整本
    if all(c['done'] for c in st['chapters']):
        mp3s = []
        for c in st['chapters']:
            p = os.path.join(book_dir, c['mp3'])
            if os.path.exists(p):
                mp3s.append(p)
        if mp3s:
            full_mp3 = os.path.join(book_dir, f"{safe_name(st['book'])}_全书.mp3")
            lst = os.path.join(book_dir, '_concat.txt')
            with open(lst, 'w', encoding='utf-8', newline='\n') as f:
                for m in mp3s:
                    f.write(f"file '{m}'\n")
            subprocess.run([config.FFMPEG, '-y', '-f', 'concat', '-safe', '0', '-i', lst,
                            '-c', 'copy', full_mp3], check=False, capture_output=True,
                           stdin=subprocess.DEVNULL)
            # 播放清单
            m3u = os.path.join(book_dir, f"{safe_name(st['book'])}_播放清单.m3u")
            with open(m3u, 'w', encoding='utf-8') as f:
                f.write('#EXTM3U\n')
                for m in mp3s:
                    f.write(f'#EXTINF:-1, {os.path.basename(m)}\n')
                    f.write(f'file:///{m.replace(chr(92), "/")}\n')
            st['status'] = 'done'
            st['full_mp3'] = os.path.basename(full_mp3)
            st['tail_stats'] = tail_stats
            save_state(book_dir, st)
            return full_mp3, st
    st['status'] = 'paused'
    save_state(book_dir, st)
    return None, st