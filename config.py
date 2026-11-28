# -*- coding: utf-8 -*-
"""
有声书生成工具 - 配置模块

路径解析规则（可移植设计，换电脑不用改代码）：
  每一条外部资源按以下顺序查找——
    ① 环境变量（见下方 AUDIOBOOK_* 名称）
    ② **项目内**约定位置：`<项目根>/models`、`/bin`、`/reference_audio`
       （单仓库布局：一切都在 audiobook_tool/ 里，这是默认情形）
    ③ **发行包内**约定位置：`<包根>/models` 等
       （打包布局：audiobook_portable/audiobook_tool + audiobook_portable/models）
    ④ 系统 PATH（ffmpeg 走 shutil.which）
    ⑤ 开发机兜底根目录（**可选**：设 AUDIOBOOK_DEV_ROOT 才启用）

仓库里不存在任何硬编码的机器路径；⑤ 仅用于开发期把资源留在仓库外时兜底。
"""
import os
import shutil

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
PACKAGE_ROOT = os.path.dirname(PROJECT_ROOT)          # 发行包根目录（若为打包布局）
OUTPUT_BASE = os.path.join(PROJECT_ROOT, 'output')      # 所有生成结果根目录（书库）
INPUT_DIR = os.path.join(PROJECT_ROOT, 'input')         # 输入目录：把电子书丢这里即可被识别
WORK_ROOT = os.path.join(PROJECT_ROOT, 'work')          # 中间文件（提取文本等）


def _env(name):
    """读环境变量覆盖值（空串视为未设置）。"""
    v = os.environ.get(name)
    return v.strip() if v and v.strip() else None


def _proj(*parts):
    """项目内约定位置（单仓库布局，优先）"""
    return os.path.join(PROJECT_ROOT, *parts)


def _pkg(*parts):
    """发行包内约定位置（打包布局）"""
    return os.path.join(PACKAGE_ROOT, *parts)


def _first_file(*cands):
    for c in cands:
        if c and os.path.isfile(c):
            return c
    return None


def _first_dir(*cands):
    for c in cands:
        if c and os.path.isdir(c):
            return c
    return None


# 开发机兜底根目录（**可选**）。设了 AUDIOBOOK_DEV_ROOT 时，程序会在
# <DEV_ROOT>/Qwen3-TTS/pretrained_models/... 这类老位置上再找一次；
# 不设就完全跳过，因此仓库里不会有任何硬编码的机器路径。
_DEV = _env('AUDIOBOOK_DEV_ROOT')


def _dev(*parts):
    """开发机兜底位置；未设 AUDIOBOOK_DEV_ROOT 时返回 None（不参与查找）。"""
    return os.path.join(_DEV, *parts) if _DEV else None


# ---- Qwen3-TTS 模型权重目录 ----
# 查找顺序：环境变量 AUDIOBOOK_MODEL_DIR → models/ 下任意 Qwen3-TTS* 目录（自动挑选）
#          → 历史固定名 → 开发机兜底。
#
# 为什么要"自动挑选"：换权重时大家通常直接覆盖/改名目录，而旧实现把目录名写死了。
# 现在同时兼容两种下载布局：
#   ① 直接解压：models\Qwen3-TTS-12Hz-1.7B-Base\config.json
#   ② ModelScope 缓存：models\Qwen--Qwen3-TTS-12Hz-1.7B-CustomVoice\snapshots\master\
# 排序规则：**Base（能克隆）优先 → 参数量大优先 → 权重文件大优先**。
def _model_dirs():
    """枚举 models/ 下所有可用的模型目录（含 modelscope 的 snapshots/<rev> 布局）。"""
    out = []
    for root in (_proj('models'), _pkg('models')):
        if not os.path.isdir(root):
            continue
        for name in sorted(os.listdir(root)):
            p = os.path.join(root, name)
            if not os.path.isdir(p):
                continue
            cands = [p]
            snap = os.path.join(p, 'snapshots')
            if os.path.isdir(snap):
                cands = [os.path.join(snap, s) for s in sorted(os.listdir(snap))
                         if os.path.isfile(os.path.join(snap, s, 'config.json'))]
            for c in cands:
                if os.path.isfile(os.path.join(c, 'config.json')) and c not in out:
                    out.append(c)
    return out


def _model_cfg(path):
    try:
        import json
        with open(os.path.join(path, 'config.json'), encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _pick_model(model_type):
    """按类型挑一个模型目录（Base / custom_voice / voice_design）。"""
    cands = [p for p in _model_dirs()
             if _model_cfg(p).get('tts_model_type') == model_type]
    if not cands:
        return None

    def rank(p):
        cfg = _model_cfg(p)
        size = {'0b6': 0, '1b7': 1}.get(str(cfg.get('tts_model_size', '')), 0)
        try:
            weight = os.path.getsize(os.path.join(p, 'model.safetensors'))
        except OSError:
            weight = 0
        return (size, weight)

    return max(cands, key=rank)


def _auto_model_dir():
    """默认模型：优先 Base（唯一支持克隆的类型）。"""
    return _pick_model('base') or _pick_model('custom_voice')


MODEL_DIR = (_env('AUDIOBOOK_MODEL_DIR')
             or _auto_model_dir()
             or _first_dir(_proj('models', 'Qwen3-TTS-12Hz-0.6B-Base'),
                           _pkg('models', 'Qwen3-TTS-12Hz-0.6B-Base'))
             or _proj('models', 'Qwen3-TTS-12Hz-0.6B-Base'))

# CustomVoice 预置音色模型（9 个精调音色 + 文字指令控风格，**不支持克隆**）。
# 没放这个模型时为 None，界面上的"预设音色"选项会自动隐藏。
MODEL_DIR_CV = _env('AUDIOBOOK_MODEL_CV_DIR') or _pick_model('custom_voice')

# ---- 音色来源 ----
#   clone  : 用你上传的参考音频克隆音色（需要 Base 模型）
#   custom : 用 CustomVoice 的 9 个预置音色 + 可选风格指令（不能克隆）
# 可以在 WebUI 的「音色设置」里按书切换；这里只是默认值。
VOICE_MODE = _env('AUDIOBOOK_VOICE_MODE') or 'clone'
CUSTOM_SPEAKER = _env('AUDIOBOOK_SPEAKER') or 'serena'
CUSTOM_INSTRUCT = _env('AUDIOBOOK_INSTRUCT') or ''

# 预置音色的中文说明（来自官方 Model Card），用于界面下拉框
CUSTOM_SPEAKER_INFO = [
    {'id': 'serena', 'label': 'Serena · 温柔年轻女声（中文）'},
    {'id': 'vivian', 'label': 'Vivian · 明亮微冷女声（中文）'},
    {'id': 'uncle_fu', 'label': 'Uncle_Fu · 低沉醇厚男声（中文）'},
    {'id': 'dylan', 'label': 'Dylan · 京腔年轻男声（中文·北京话）'},
    {'id': 'eric', 'label': 'Eric · 成都话男声（中文·四川话）'},
    {'id': 'ryan', 'label': 'Ryan · 节奏感强男声（英文）'},
    {'id': 'aiden', 'label': 'Aiden · 阳光美式男声（英文）'},
    {'id': 'ono_anna', 'label': 'Ono_Anna · 轻快日语女声（日语）'},
    {'id': 'sohee', 'label': 'Sohee · 温暖韩语女声（韩语）'},
]

# 默认克隆参考音频（用户自备，通常有版权，不入库）
# ref_clip_full.wav 的问题：8.60s 里只有 4.60s 真实语音、静音占 47%，
# 且是三段独立台词拼在一起。ICL 克隆模式下模型直接以这段音频的 codec token 为条件，
# 参考不干净 → 音色不稳（实测会出现"整段换人""段首换人"）。
# ref_tight.wav 由 build_tight_ref.py 生成：压缩静音、保留同一段语音，6.08s。
# 实测（6 段对照，统一声纹锚点）：相似度 0.830 vs 0.818，谱平坦度 0.003 vs 0.015。
DEFAULT_REF_AUDIO = (_env('AUDIOBOOK_REF_AUDIO')
                     or _first_file(_proj('reference_audio', 'ref_tight.wav'),
                                    _pkg('reference_audio', 'ref_tight.wav'),
                                    _dev('reference_audio', 'ref_tight.wav'))
                     or _proj('reference_audio', 'ref_tight.wav'))


def _default_ref_text():
    """参考音频对应的文本 —— 必须与参考音频的**实际内容一致**。

    优先级：AUDIOBOOK_REF_TEXT 环境变量 → reference_audio/ref_text.txt → 空串。
    参考音频是使用者自备的版权素材，所以这里**不内置任何具体台词**；
    文本不匹配会让 ICL 克隆明显失真（音色不稳、整段换人）。
    """
    v = _env('AUDIOBOOK_REF_TEXT')
    if v:
        return v
    # 环境变量直接从文件读（避免 bat/PowerShell 传中文文本的编码坑）
    pf = _env('AUDIOBOOK_REF_TEXT_FILE')
    if pf:
        if not os.path.isabs(pf):
            pf = os.path.join(PROJECT_ROOT, pf)
        if os.path.isfile(pf):
            try:
                with open(pf, encoding='utf-8-sig') as f:
                    t = f.read().strip()
                if t:
                    return t
            except OSError:
                pass
    p = _first_file(_proj('reference_audio', 'ref_text.txt'),
                    _pkg('reference_audio', 'ref_text.txt'))
    if p:
        try:
            # utf-8-sig: 兼容记事本/OneDrive 可能写入的 BOM
            with open(p, encoding='utf-8-sig') as f:
                t = f.read().strip()
            if t:
                return t
        except OSError:
            pass
    return ''


DEFAULT_REF_TEXT = _default_ref_text()

# ---- 推理精度 ----
# 实测（2026-11-17，4070S 12G，同一段文本、固定种子，见 tools/precision_test.py）：
#
#   talker（语言模型）:
#     bf16 : sim 0.844  flat 0.0245  hf 0.412  17.3s  峰值 4.31 GiB  ← 采用（官方评测也是 bf16）
#     fp16 : sim 0.851  flat 0.0238  hf 0.404  17.3s  峰值 4.31 GiB（差别在采样噪声内）
#     fp32 : sim 0.832  flat 0.0255  hf 0.407  16.0s  峰值 7.89 GiB（显存翻倍、没有收益）
#   结论：语言模型用 bf16 就是最优。fp32 不会更准（模型本身就是 bf16 训的），
#   只在"数值复现"上有意义；fp16 与 bf16 同速同占用，没有理由换。
INFER_DTYPE = 'bf16'         # 'bf16' | 'fp16' | 'fp32'（仅影响 talker）

#   码本解码器（speech tokenizer / vocoder）:
#     同一串 code 分别用 bf16 / fp32 解码，残差 SNR 只有 37 dB —— 也就是
#     bf16 解码确实在最后一道工序引入了可测量的量化噪声；
#     fp32 解码的谱平坦度 0.0207 vs 0.0216、6-9kHz 平坦度 0.347 vs 0.351（略更干净）。
#
#     但**在 12G 卡上不能无脑开**：实测 fp32 解码器 + batch=4 时
#     torch 显存峰值 8.99 GiB、**预留 14.04 GiB** —— 超出 12 GiB，溢出到共享内存，
#     会把速度拖慢（WDDM）。同一个 4070S 上 bf16 解码 + batch=4 是 5.89 / 8.29 GiB，很稳。
#     所以默认 'auto'：
#        显存 >= 15 GiB   → fp32（富余充足）
#        BATCH_SIZE <= 2  → fp32（批小，峰值可控）
#        其余（12G + batch 4 这种）→ bf16
#     收益本身只有 ~1% 的谱指标，所以"稳"比"多 1%"重要。
CODEC_FP32 = 'auto'          # True | False | 'auto'

# ---- TTS 采样参数 ----
# 库的硬默认是 do_sample=True / temperature=0.9 / top_p=1.0 / repetition_penalty=1.05，
# 那是"追求多样性"的探索配置；对"上千段都要像同一个人"的有声书是反向的。
# 6 段对照实测（CAM++ 声纹相似度越高越像参考音色，谱平坦度越低越干净）：
#   库默认 temp0.9/top_p1.0/1600 : 0.797 ± 0.036, 最低 0.736, 谱平坦度 0.014,
#                                  且出现 127.9s 撞顶失控段（就是"杂音"的来源）
#   temp0.7/top_p0.9/2048        : 0.780 ± 0.029  ← 更差，不用
#   temp0.5/top_p0.9/rep1.15/2048: 0.830 ± 0.012, 最低 0.815, 谱平坦度 0.003 ← 采用
#   do_sample=False 贪心          : -0.053（完全不是参考音色）+ 谱平坦度 0.353，禁用
#
# 换成 1.7B 后重测（2026-11-17，同一批 3 段 91/65/44 字，CAM++ 相似度 / 谱平坦度）：
#   temp0.5 top_p0.9 rep1.15 原配置 : 0.883 / 0.0157（下面这组参数的基线）
#   库默认 temp0.9 top_p1.0 top_k50 : 0.880 / 0.0175
#   temp0.7 top_p0.95 top_k40 +      : 0.880 / 0.0133 ← 平坦度最低（最干净），采用
#   subtalker 0.6/0.9/25
# 结论：1.7B 对 temp 远没有 0.6B 敏感（0.5→0.9 只差 0.003 相似度），
# 真正影响"干不干净"的是**子码本采样**（subtalker_*），库默认 0.9/1.0 太散，
# 16 个码本里后 15 个一散，听感就是"沙、毛、电"。
TEMPERATURE = 0.7
TOP_P = 0.95
TOP_K = 40
REPETITION_PENALTY = 1.05

# 子码本（sub-talker）采样：每帧 16 个码本里第 2~16 个由它生成。
# 库默认 subtalker_temperature=0.9 / top_p=1.0 / top_k=50，几乎等于不约束。
# 收紧到 0.6 / 0.9 / 25 后谱平坦度从 0.0175 降到 0.0133，而相似度不掉。
SUBTALKER_DOSAMPLE = True
SUBTALKER_TEMPERATURE = 0.6
SUBTALKER_TOP_P = 0.9
SUBTALKER_TOP_K = 25

# 非流式（一次性给全文本）而不是模拟流式。离线合成整段时上下文更完整，
# 实测非流式的停顿结构更接近朗读（段长 +0.7s、内部停顿更规整）。
NON_STREAMING = True

# 每段生成几个候选、按综合分挑最好的一个。
# 1 = 关（最省时）；2~3 能明显减少"某一段突然糊/突然换人/尾巴被切"的概率。
# 显存/内存不是瓶颈时建议 2；对质量最敏感的书稿可用 3。
BEST_OF = 2

# ---- 参考音频净化（refprep.py）----
# 实测用户上传的参考音频峰值只有 -26.8 dBFS、47% 是静音、频响闷（4~8kHz 仅 1.5%）。
# 克隆是拿参考音频的 codec token 当条件的：条件脏 → 合成继承脏。
# 打开后会自动拉满电平、去首尾静音、压内部长停顿、限长，并打印体检报告。
REF_PREP_ENABLED = True

# 体检提示里两条"主观项"的开关（默认开启，判据已修正）
#   REF_WARN_FRAGMENTS —— 真实停顿（≥0.4s 的段间空隙）≥2 处才提示。
#                          不再用"VAD 段数/最长连续段"判断：合成音色在音节之间常有
#                          0.02~0.2s 的能量凹陷，会被 VAD 切出十几段，但听感是连续的。
#   REF_WARN_DULL      —— 只 4~8kHz 占比 <1%（接近电话带宽/重降噪）时才提示。
#                          女声、轻声、近讲录音低频占比天然偏高，旧阈值（<3%）会稳定误伤。
REF_WARN_FRAGMENTS = True
REF_WARN_DULL = True

# ---- 响度（postproc.py）----
# 每段独立合成 → 电平天然有 ±3~6dB 抖动；不统一的话听感"忽大忽小"，
# 比音色问题更刺耳。段级统一到 target，整章再用 ffmpeg loudnorm 两遍法到 LUFS。
LOUDNESS_NORM = True
TARGET_SPEECH_DBFS = -20.0    # 段级语音电平（dBFS）
CHAPTER_LUFS = -18.0          # 整章响度（有声书通行 -18 ~ -23 LUFS）
CHAPTER_TP = -1.5             # 整章真峰值上限（dBTP）

# TTS 参数
BATCH_SIZE = int(_env('AUDIOBOOK_BATCH_SIZE') or 4)
                             # 批量推理 4 段比逐段快 4.5 倍（26s/段 vs 116s/段），
                             # 且质量无差别（实测 0.821±0.011 vs 0.830±0.012）。
                             # 显存够大时可用 AUDIOBOOK_BATCH_SIZE=8（RTX 3080 20G 实测
                             # 13.3GB、无溢出、约 8s/段；16 会 WDDM 溢出到共享内存反而变慢）。
MAX_NEW_TOKENS = 2048        # 恢复库默认；原先 1600 会让长段撞顶被截断→产生噪声尾
# 段长上限：**只用来切超长段落**，不是切分依据（段落才是切分依据）。
# 205 → 105 那次 A/B 是在"按句末标点额外断段"的旧实现下测的：105 字 + 0.45s
# 段间静音被听感判定为"语速和声音控制都比较好、没有奇怪杂音"，205 字被指"有点赶"。
# v5 改成"段落即段"后，105 会把 150 字左右的段落白切一刀（多一次合成、多一个接缝），
# 故上限放宽到 130。同一本书实测：段数 2043 → 2668（+31%，换来源是一致的段落停顿），
# 停顿落在真实段落边界的比例 26% → 82%，全书中句硬切从 151 段降到 2 段。
MAX_CHARS_PER_SEG = 130

# 短段落并入邻段的门槛（字）。"住手！""是吗？"这类单句对白若各成一段，
# 每个都要单独调一次模型、还多一个接缝；短于这个长度的段落并入下一段。
# 但两句都以引号开头时（多半换了个人说话）不合并，见 split_segments。
SHORT_PARA_MERGE = 20

# 切分算法版本。**任何切分逻辑的改动都必须 +1**，因为它会被算进段缓存指纹
# （engine.chunk_cache_key）。否则"上限没变但算法变了"会导致旧段被静默复用，
# 出现音频与文本错位 —— 与 205→105 那次是同一类 bug。
#   v1: 原实现（二级切分只在首段生效，标点集合只有中文标点）
#   v2: 原子片段 + 贪心合并；扩展标点（/ \ ＞ ][ 等）；强制切分兜底
#   v3: 换行当硬边界（标题/小标题/对白各成一段）；硬折行仍会接回；
#       标题行的全角空格转逗号（修"第一章黑衣游魂那一晚……"粘成一句、无停顿）
#   v4: 删掉"按句末标点断段"（标点停顿模块整体移除）：块内只按字数贪心合并
#   v5: 段落即段：一行一段落（标题/硬折行/纯符号行单独修正），字数上限只切
#       超长段落，短段落并入邻段 —— 段落边界就是接缝
SEG_VERSION = 5

BAD_DUR = 70.0               # 段时长上限（2048 token @12Hz ≈ 170s，留足余量）
SEG_SILENCE_SEC = 0.45       # 段间静音（评测基准值；原 0.30）
SAMPLE_RATE = 24000

# 段间静音是**唯一**的停顿旋钮：Qwen3-TTS 是端到端模型，没有「停顿时长」参数，
# 句内与标点停顿全由模型按语义自己决定，改不了。
# 曾有一套"按标点逐项设停顿"（PAUSE_*，在句末标点处额外切段）——已删除：
# 它只能切句末，逗号永远留在段内，标点时长其实不可控，多切出来的段还白花算力。


# ---- 段尾完整性保护 ----
# Qwen3-TTS 偶尔会在最后一个字/韵尾前提前 EOS：听感是“最后一个字没念完，
# 就直接接下一段”。它不是音色问题，质检门（声纹/噪声）也抓不到。
# 这里用两个廉价信号识别：
#   tail_sil  —— 段尾到最后一个有声采样的静音长度（自然收尾通常 >= 0.10s）
#   last_rms  —— 最后 0.2s 的 RMS（截断时仍有较高能量，然后骤然进入段间静音）
# 命中后按批重生成（批内重复该段做多次采样），选“尾巴最长 + 收尾能量最低”的一版。
# 只影响选哪一版音频，不改变文本/分段/音色，因此不进 chunk 指纹。
TAIL_GUARD_ENABLED = True
TAIL_MIN_SIL = 0.06          # 段尾静音短于此……
TAIL_MAX_RMS = 0.04          # ……且最后 0.2s RMS 高于此 → 疑似截断
TAIL_RETRY_ROUNDS = 2        # 最多重试几轮；重试走 batch，不会退化成逐段慢跑

# ---- 段级质检（quality.py）----
# 原来只用"时长<=60s"判异常，抓不到两类真实缺陷：
#   ① 整段是别人的声音但时长/音量都正常（实测占 0.3%，相似度 0.32~0.59）
#   ② 段首或局部换人、之后自己找回（整段平均看不出来）
GATE_ENABLED = True
SIM_MIN = 0.62               # 整体声纹相似度下限（正常段 P1=0.711，跑偏段 0.32~0.59）
WIN_SIM_MIN = 0.45           # 段内 3s 滑窗最低相似度（抓"局部换人"）
WIN_RMS_FLOOR = 0.010        # 滑窗只用"真有语音能量"的窗，避免换气/停顿造成假阳性
FLATNESS_MAX = 0.08          # 谱平坦度上限（正常 ~0.014，退化噪声段 0.21~0.35）
# 电音检测：6-9kHz 谱平坦度下限。自然语音该频段含大量非周期成分（气声/齿音/摩擦音），
# 被过度谐波化后听感即"电音"。实测分布（同一生产函数，逐段）：
#     真实人声            0.18 ~ 0.23
#     本项目旧书稿(205字)   均值 0.227  最低 0.188  (60 段)
#     Qwen3-0.6B 全章526段  均值 0.113  最低 0.052  P0.5 0.060
#     Qwen3-1.7B(12段)     均值 0.105  最低 0.053
#     LongCat-AudioDiT-1B  均值 0.027  最高 0.032  ← 听感判定"电音严重"
# 取 0.04 = 两侧的几何中点 (0.0321*0.0516)^0.5 = 0.0407，两边各约 1.25 倍余量。
# 注意该缺陷与推理设置无关（nfe 16/32/64、apg/cfg 均约 0.025），属模型固有特性。
HF_TONALITY_MIN = 0.04
HF_TONALITY_MIN_DUR = 3.0    # 只对 >=3s 的段查电音；短段该谱统计量方差大（实测最低值
                             # 0.0516 就出现在一个 5.3s 段上）
GATE_MAX_ATTEMPTS = 3        # 一段最多重生成次数；全不达标时保留最好的一次

# 太短的段（章节标题、"住手！"这类）声纹 embedding 本身不稳，拿它判"音色跑偏"
# 会误报并白白触发重生成。低于这个时长只查时长/噪声，不算声纹相似度。
SIM_MIN_DUR = 1.5

# 说话人验证模型（CAM++，192 维声纹），质检门用它判断"像不像参考音色"。
# 取自 CosyVoice2-0.5B 仓库；本发行包已随附于 models/campplus.onnx（27MB）。
CAMPPLUS_ONNX = (_env('AUDIOBOOK_CAMPPLUS')
                 or _first_file(_proj('models', 'campplus.onnx'),
                                _pkg('models', 'campplus.onnx'),
                                _dev('CosyVoice', 'pretrained_models',
                                     'CosyVoice2-0.5B', 'campplus.onnx'))
                 or _proj('models', 'campplus.onnx'))

# 注：曾有一套"停顿校正"（pacing.py，把句间停顿按分位数拉长），已删除。
# 原因是它基于一个错误诊断——以为"赶"是停顿太短；实测主因是**段太长**。
# 详见发行包内 tts_eval/README.md 的踩坑记录。

# 整章 mp3 的编码质量（LAME VBR 0=最好 9=最差）。
# 原来是 2（24kHz 单声道约 70 kbps）。实测同一份母带对比（tools/compare_two_detail.py）：
#   q2  70kbps : 与母带 SNR 26.5 dB   flat 0.0072  341 KB/39.8s
#   q0  89kbps : 与母带 SNR 30.4 dB   flat 0.0071  432 KB/39.8s   ← 采用（体积只 +27%）
#   128k       : 与母带 SNR 25.7 dB   flat 0.0073  623 KB/39.8s（VBR 到 128k 反而没更好）
#   aac 96k    : 与母带 SNR 34.3 dB   flat 0.0124  506 KB（HF 保留最好，但兼容性差）
# 结论：q0 是性价比拐点；再往上要到无损才有意义（见 ARCHIVE_FLAC）。
MP3_QUALITY = _env('AUDIOBOOK_MP3_Q') or '0'

# 是否额外存一份无损 FLAC（整本）。默认关：一本 20 万字的书约 3~4 GB。
# 需要"母带级"存档时打开，或者给 AUDIOBOOK_ARCHIVE_FLAC=1。
ARCHIVE_FLAC = (_env('AUDIOBOOK_ARCHIVE_FLAC') or '').strip().lower() in ('1', 'true', 'yes')

# ---- 语速（变速不变调）----
# Qwen3-TTS 本身没有"语速"参数（Base 不支持 instruct，模型是照着参考音频的节奏说的），
# 所以在**章节后处理**阶段用 ffmpeg 做时间伸缩：只改节奏，不改音高/音色。
#
# 实测（tools/rate_test.py，同一段 18.6s 真实语音，slow=0.90x / fast=1.10x）：
#   方案                              时长比     基频     LTAS 偏差
#   原始                              —          287 Hz   —
#   atempo 0.90                       1.111 ✓    285 Hz   0.51 dB   ← 采用
#   atempo 1.10                       0.909 ✓    290 Hz   0.18 dB
#   rubberband 0.90 (formant=preserved) 1.111 ✓  290 Hz   1.82 dB
#   rubberband 0.90 (调参后最好的一档)    1.111 ✓  287 Hz   2.55 dB
# 结论：±15% 以内 atempo 的频谱保真度明显更好（WSOLA），基频完全没变。
# 范围建议 0.7~1.3；再往外套会开始"发闷/发飘"。
SPEECH_RATE = 1.0

# 变速滤波器：'atempo'（默认，实测更干净）| 'rubberband'（备选）
RATE_FILTER = _env('AUDIOBOOK_RATE_FILTER') or 'atempo'

# ---- 音频工具 ffmpeg / ffprobe ----
# 查找顺序: 环境变量 -> 项目内 bin/ -> 发行包内 bin/ -> 系统 PATH


def _tool(exe, env_name):
    p = _env(env_name)
    if p and os.path.isfile(p):
        return p
    p = _first_file(_proj('bin', exe), _pkg('bin', exe))
    if p:
        return p
    w = shutil.which(exe.replace('.exe', ''))
    return w or exe


FFMPEG = _tool('ffmpeg.exe', 'AUDIOBOOK_FFMPEG')
FFPROBE = _tool('ffprobe.exe', 'AUDIOBOOK_FFPROBE')

for d in (OUTPUT_BASE, INPUT_DIR, WORK_ROOT):
    try:
        os.makedirs(d, exist_ok=True)
    except OSError as e:
        # 这里失败几乎是「目录不可写」，而不是代码问题。WinError 5 最常见的两个来源：
        #   ① 放在 Windows「受控文件夹访问」保护的目录里（文档 / 桌面 / 图片 / 视频）
        #   ② 放在 Program Files 这类需要管理员权限的位置
        # 直接抛 PermissionError 的话用户只会看到一行 WinError 5，完全不知道怎么办。
        raise SystemExit(
            f'\n[启动失败] 无法创建目录：{d}\n'
            f'  原因：{e}\n'
            '  最常见的情况：项目放在 Windows 的「受控文件夹访问」保护目录里'
            '（文档 / 桌面 / 图片 / 视频），或被放进了 Program Files。\n'
            '  解决：把整个项目目录移到普通位置（例如 D:\\audiobook-tool-studio）再启动。\n'
            '  也可以在「Windows 安全中心 → 病毒和威胁防护 → 受控文件夹访问」里放行。\n')