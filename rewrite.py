# -*- coding: utf-8 -*-
"""智能改写建议：把多音字换成"同音的单音字"，让模型不可能读错。

两条判断路径（对应用户的两种诉求）：

  ① 固定搭配：pypinyin 给出**词内**读音，与该字的"默认读音"不一致
     （银行 háng、长假 cháng、喝彩 hè、音乐 yuè）。
     → 把该字换成"默认就读这个音"的常用单音字（航、常、贺、月）。
     产出：`银行 → 银航` 这种**词级替换规则**。

  ② 词性：地/得 作结构助词时读轻声 de，组合无限（高兴地、慢慢地、七嘴八舌地……）。
     用 jieba.posseg 判断词性：
       · 词性以 u 开头（uv/ud/uj…）= 助词 → 归入**单字规则** `地 → 的`；
       · 其它词性（土地/n、地方/n、觉得/v、得到/v…）→ 归入**例外词**（不替换）。
     这样"无限组合"由一条单字规则覆盖，例外词只列真正的名词/动词，列表很短。

所有产出都只是**建议**，不直接改文本：由操作者审核、勾选后写入「替换规则 / 例外词」。

依赖：pypinyin、jieba（纯 Python，已随包提供；缺失时接口返回明确提示）。
"""
import collections
import os
import re

# 只扫常见多音字：pypinyin 里"多读音"的字有 8000+，绝大多数是生僻字，
# 全量扫描会让审核列表失去意义。这是按拼音教材整理的常用多音字表。
POLY_CHARS = (
    '行重长乐觉调数学率露弹折吓间系传尽量假卡模燕炮载教冠着地得和还都只种中'
    '为相更难宁弄片迫铺强亲曲圈任散扫色厦舍盛石识属说宿缩提挑帖吐拓瓦尾鲜削'
    '血咽应脏扎粘朝正症殖轴转赚钻作坐分干供骨喝划会几结解卷看空累落秘磨排奇'
    '浅切券雀丧刹扇上少蛇什似省土吞屯文兴押佣与咱炸占涨挣撞兹卒背奔屏'
)

CJK = re.compile(r'[\u4e00-\u9fa5]')
SENT = re.compile(r'[^。！？；\n]{2,}[。！？；]?')

# 同音替换的"顺眼"优先级：同音、常见、语义中性（自动挑选不对味时兜底）
PREFER = {
    'de': '的', 'hang2': '航', 'chong2': '虫', 'zhang3': '掌', 'zhong4': '众',
    'chang2': '常', 'yue4': '月', 'jia4': '架', 'he4': '贺', 'wei2': '维',
    'shao4': '少', 'dan4': '蛋', 'tan2': '谈', 'jian4': '见', 'xi4': '细',
    'ji4': '记', 'chuan2': '船', 'lu4': '路', 'lou4': '漏', 'zhe2': '哲',
    'zhao2': '招', 'mo2': '摩', 'lv4': '律', 'zhuo2': '卓',
}

MAX_RANK = 3600          # 同音字必须够常用（jieba 词频排名），否则宁可不给建议
PAIR_CHARS = 80          # 单次扫描最多产出多少条"固定搭配"建议

_state = {}


def available():
    try:
        import jieba          # noqa: F401
        import pypinyin       # noqa: F401
        return True, ''
    except Exception as e:    # noqa: BLE001
        return False, f'缺少依赖（pypinyin / jieba）：{e}'


def _ensure():
    """惰性初始化：默认读音表 + 常用字排名（约 1 秒，只做一次）。"""
    if _state:
        return _state
    from pypinyin import pinyin, TONE3
    from pypinyin.pinyin_dict import pinyin_dict

    default = {}
    for cp in pinyin_dict:
        ch = chr(cp)
        default[ch] = pinyin(ch, style=TONE3, heteronym=False)[0][0]

    freq = collections.Counter()
    word_freq = {}
    import jieba
    try:
        with open(os.path.join(os.path.dirname(jieba.__file__), 'dict.txt'),
                  encoding='utf-8') as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2:
                    fr = int(parts[1])
                    word_freq[parts[0]] = fr
                    for ch in parts[0]:
                        freq[ch] += fr
    except (OSError, ValueError):
        word_freq = {}               # 词典没读到：has_dict=False，词性兜底整体不启用
    rank = {ch: i for i, (ch, _) in enumerate(freq.most_common(), 1)}

    by_read = collections.defaultdict(list)
    for ch, rd in default.items():
        if rank.get(ch, 99999) <= MAX_RANK:
            by_read[rd].append(ch)
    for rd in by_read:
        by_read[rd].sort(key=lambda c: rank.get(c, 99999))

    _state.update({'pinyin': pinyin, 'TONE3': TONE3, 'default': default,
                   'by_read': by_read, 'rank': rank, 'word_freq': word_freq,
                   'has_dict': bool(word_freq)})
    return _state


def homophone(ch, syl):
    """给读音 syl 找一个"默认读音就是它"的常用字（找不到返回空串）。"""
    st = _ensure()
    if syl in PREFER and PREFER[syl] != ch:
        return PREFER[syl]
    if st['default'].get(ch) == syl:
        return ''                      # 默认就读这个音，不用换
    for c in st['by_read'].get(syl, []):
        if c != ch:
            return c
    return ''


def _sample(text, pos, n=34):
    a = max(0, pos - n // 2)
    return text[a:a + n].replace('\n', ' ').strip()


# 「得」读 dé / děi 的词（这些不能换成"的"）
DE_WORDS = {
    '得到', '得意', '得力', '得罪', '得失', '得益', '得手', '得逞', '得救', '得奖',
    '得病', '得空', '得闲', '得以', '得体', '得宠', '得势', '得胜', '得悉', '得知',
}

# 「地」读 dì 的常用词（词尾是"地"的二三字词）
DI_WORDS = {
    '土地', '草地', '大地', '场地', '基地', '阵地', '外地', '本地', '当地', '各地',
    '遍地', '陆地', '高地', '湿地', '领地', '驻地', '营地', '盆地', '田地', '耕地',
    '荒地', '余地', '境地', '坟地', '墓地', '林地', '山地', '沙地', '雪地', '属地',
    '腹地', '要地', '重地', '禁地', '就地', '特地', '产地', '异地', '实地', '圣地',
    '宝地', '福地', '绝地', '死地', '生地', '熟地', '旱地', '洼地', '坡地', '平地',
    '目的地', '所在地', '根据地', '发源地', '殖民地', '集散地', '中转地',
}
# 「地」在词首时读 dì（记录在此备查；词首的「地」不再按助词处理，一律进例外）
DI_SUFFIX = set('方区址铁图下上板毯球面产主壳雷狱道步貌基窖震质形势位盘段带层表界点域牢宫皮滩洼')
# 两字词以"地"结尾时，前一个字属于这些多半是 dì 词
DI_PREFIX = set('土草大场基阵营驻领湿荒耕盆田墓坟雪沙山林空地内外本当异圣禁重要属腹遍就平高低陆滩特产实宝福绝死生熟旱洼坡特')

# ── 词性 → 读音 ──────────────────────────────────────────────────
# 什么时候用：pypinyin 只给出"默认读音"（说明它没认出这个词）时，才拿词性兜底。
# 为什么不直接覆盖：jieba 对动宾结构常标成名词（弹琴/n、铺床/n、种地/n、首都/d），
# 直接按词性改会把「弹琴」改错；pypinyin 的词组表对这类词反而更准。
POS_READINGS = {
    '处': {'v': 'chu3', 'n': 'chu4'},
    '数': {'v': 'shu3', 'n': 'shu4'},
    '行': {'v': 'xing2', 'n': 'hang2'},
    '分': {'v': 'fen1', 'n': 'fen4'},
    '种': {'v': 'zhong4', 'n': 'zhong3', 'm': 'zhong3'},
    '长': {'v': 'zhang3', 'a': 'chang2'},
    '少': {'a': 'shao3', 'n': 'shao4'},
    '干': {'v': 'gan4', 'a': 'gan1'},
    '藏': {'v': 'cang2', 'n': 'zang4'},
    '曲': {'n': 'qu3', 'v': 'qu1', 'a': 'qu1'},
    '散': {'v': 'san4', 'a': 'san3'},
    '空': {'a': 'kong1', 'v': 'kong4', 'n': 'kong1'},
    '尽': {'d': 'jin3', 'v': 'jin4'},
    '为': {'p': 'wei4', 'v': 'wei2'},
    '还': {'v': 'huan2', 'd': 'hai2'},
    '都': {'d': 'dou1', 'n': 'du1'},
    '只': {'d': 'zhi3', 'm': 'zhi1'},
    '相': {'n': 'xiang4', 'd': 'xiang1', 'v': 'xiang1'},
    '将': {'n': 'jiang4', 'd': 'jiang1', 'p': 'jiang1'},
    '难': {'a': 'nan2', 'n': 'nan4'},
    '背': {'n': 'bei4', 'v': 'bei1'},
    '朝': {'p': 'chao2', 'v': 'chao2', 'n': 'zhao1'},
    '卷': {'v': 'juan3', 'n': 'juan4'},
    '扇': {'n': 'shan4', 'v': 'shan1'},
    '钻': {'v': 'zuan1', 'n': 'zuan4'},
    '弹': {'v': 'tan2', 'n': 'dan4'},
    '钉': {'n': 'ding1', 'v': 'ding4'},
    '铺': {'v': 'pu1', 'n': 'pu4'},
}


def _pos_group(flag):
    """把 jieba 词性归成粗类：n/v/a/d/p/c/u/m。"""
    if not flag:
        return ''
    if flag.startswith('n'):
        return 'n'
    if flag.startswith('v'):
        return 'v'
    if flag.startswith('a') or flag in ('z', 'b'):
        return 'a'
    for g in ('d', 'p', 'c', 'u', 'm', 'q'):
        if flag.startswith(g):
            return 'm' if g == 'q' else g
    return ''


# 「得」读轻声 de 的固定词（不动，也不用进例外）
DE_DE_WORDS = {
    '觉得', '记得', '懂得', '晓得', '认得', '舍得', '免得', '使得', '显得',
    '不由得', '怪不得', '舍不得', '省得', '乐得',
}
# 「得」读 dé 的固定词（必须保护，否则会被改成"的"）
DE_DE_DÉ = DE_WORDS | {
    '值得', '取得', '获得', '求得', '赢得', '博得', '难得', '得益', '得手',
}


def _classify(word, flag, ch):
    """判断词里的 地/得 该怎么处理。

    返回 'pos'（助词，建议改成"的"）| 'exc'（实词，建议进例外词）| 'skip'（不用管）
    """
    if ch == '地':
        if word in DI_WORDS:
            return 'exc'
        if word == '地':
            return 'pos'
        if word.endswith('地') and len(word) > 1:
            # 两字词：土/草/特/产… + 地 读 dì；其余（猛地/虔诚地）是助词
            return 'exc' if (len(word) == 2 and word[0] in DI_PREFIX) else 'pos'
        if word.startswith('地') and len(word) > 1:
            return 'exc'          # 助词「地」只出现在词尾/单字，词首的「地」一律读 dì
        return 'skip'
    # 得
    if word in DE_DE_DÉ:
        return 'exc'
    if word in DE_DE_WORDS:
        return 'skip'
    if word == '得':
        return 'exc' if flag.startswith(('v', 'd', 'p')) else 'pos'
    if word.endswith('得') and flag.startswith('u'):
        return 'pos'          # jieba 把"跑得"整块标成 ud 时也按助词处理
    if word.startswith('得') and len(word) > 1:
        return 'exc'          # 得到 / 得意 / 得罪…
    return 'skip'             # 多字词里的"得"（觉得/取得/显得）一律不动


def analyze(text, chars=None, limit=900):
    """扫描文本，返回建议列表（每条都是**整词一次改到位**）。

    每项：{kind, word, suggest, count, sample, reason}
      kind='pos'       地/得 判定为助词 → 词级建议（高兴地 → 高兴的）
      kind='exception' 地/得 判定为实词 → 放进例外词（土地/地方/得到…）
      kind='pair'      固定搭配（银行 → 银航；重重 → 虫虫）
    """
    st = _ensure()
    pinyin, TONE3 = st['pinyin'], st['TONE3']
    default = st['default']
    wf = st['word_freq']
    has_dict = st['has_dict']
    import jieba.posseg as ps

    target = (set(chars) if chars else set(POLY_CHARS)) & set(default)

    pair_cnt = collections.Counter()
    pair_sample, pair_reason = {}, {}
    exc_cnt, exc_sample = collections.Counter(), {}
    pos_cnt, pos_sample = collections.Counter(), {}

    for sent in SENT.findall(text):
        sent = sent.strip()
        if not sent or not (target & set(sent)):
            continue
        prev = ''
        base = 0
        for w in ps.cut(sent):
            word, flag = w.word, w.flag
            at = sent.find(word, base)
            if at < 0:
                at = base
            base = at + len(word)
            if not (target & set(word)):
                prev = word
                continue

            # ── 地 / 得：按词性决定"改"还是"保护" ──
            if '地' in word or '得' in word:
                ch = '地' if '地' in word else '得'
                cls = _classify(word, flag, ch)
                if cls == 'pos':
                    idx = word.index(ch)
                    if len(word) == 1:
                        wd = (prev + word) if (prev and CJK.match(prev)
                                               and len(prev) <= 4) else ''
                    elif idx == len(word) - 1:
                        wd = word
                    elif idx > 0:
                        wd = word[:idx + 1]
                    else:
                        wd = (prev + ch) if prev else ''
                    if wd and wd.endswith(ch):
                        neww = wd[:-1] + '的'
                        pos_cnt[(wd, neww)] += 1
                        pos_sample.setdefault((wd, neww), _sample(sent, at))
                elif cls == 'exc':
                    exc_cnt[word] += 1
                    exc_sample.setdefault(word, _sample(sent, at))
                prev = word
                continue

            # ── 其它多音字：整词一次性改（同一个词里的重复字一起改） ──
            wp = pinyin(word, style=TONE3, heteronym=False)
            new_chars = list(word)
            reasons = []
            for k, ch in enumerate(word):
                if ch not in target:
                    continue
                ctx = wp[k][0] if k < len(wp) else ''
                dflt = default.get(ch, '')
                by_pos = False
                # 词性兜底只用于"jieba 词典里没有的生词"（wf==0）且长度≥2：
                #   · 单字成词不能用——会变成"长→常"这种全文规则，把"成长"也改掉；
                #   · 常见词不能用——jieba 对动宾结构常标错（弹琴/n、铺床/n、行囊/n、干活/a）。
                if (has_dict and len(word) >= 2 and (not ctx or ctx == dflt)
                        and ch in POS_READINGS and wf.get(word, 0) == 0):
                    pr = POS_READINGS[ch].get(_pos_group(flag), '')
                    if pr and pr != dflt:
                        ctx, by_pos = pr, True
                if not ctx or not dflt or ctx == dflt:
                    continue
                if (not by_pos
                        and ctx.rstrip('012345') == dflt.rstrip('012345')
                        and wf.get(word, 0) > 800):
                    continue
                h = homophone(ch, ctx)
                if h:
                    new_chars[k] = h
                    reasons.append(f'{ch}读{ctx}' + ('（词性）' if by_pos else ''))
            if len(word) == 1:
                prev = word
                continue                 # 单字词不产生规则（会变成全文替换）
            if reasons and ''.join(new_chars) != word:
                key = (word, ''.join(new_chars))
                pair_cnt[key] += 1
                pair_sample.setdefault(key, _sample(sent, at))
                pair_reason.setdefault(key, '、'.join(reasons[:2]))
            prev = word

    items = []
    for (wd, neww), n in pos_cnt.most_common(400):
        items.append({'kind': 'pos', 'word': wd, 'suggest': neww, 'count': n,
                      'sample': pos_sample.get((wd, neww), ''),
                      'reason': '助词，读轻声 de'})
    for word, n in exc_cnt.most_common(120):
        items.append({'kind': 'exception', 'word': word, 'suggest': '', 'count': n,
                      'sample': exc_sample.get(word, ''),
                      'reason': '实词，保持原读音'})
    pairs = sorted(pair_cnt.items(), key=lambda kv: -kv[1])[:PAIR_CHARS]
    for (word, new), n in pairs:
        items.append({'kind': 'pair', 'word': word, 'suggest': new, 'count': n,
                      'sample': pair_sample.get((word, new), ''),
                      'reason': pair_reason.get((word, new), '')})
    return items[:limit]
