# -*- coding: utf-8 -*-
"""多音字（发音词典）：在文本预处理阶段做"同音字替换"。

为什么是这个方案：Qwen3-TTS 是端到端语言模型，没有 SSML / 拼音标注接口，
它读什么完全取决于输入文本。要让"银行"读 yínháng 而不是 yínxíng，
唯一可靠的办法是把「银行」改写成读音相同的「银航」——模型读出来就是对的。
只改送进模型的文字，书稿原文不动。

一张表，两种行（都在「多音字」页维护）：

  规则（entries，强制替换）：`词 → 同音写法`
      {"word": "银行", "say": "银航", "enabled": true, "note": "háng"}
      命中的词按替换写法朗读，用于多音字、人名地名、固定搭配。

  例外（protect，永不修改）：只要词
      {"word": "地方", "enabled": true, "note": "dì"}
      命中的词**原样保留**，优先级高于规则，还能挡住里面更短的规则词
      （例外有"银行"、规则有"行"时，"银行"不会被改）。

要点：
  · 按词（不是按字）匹配，长词优先（"重庆"优先于"重"）；
  · 只扫一遍，替换出来的字不会再被别的规则替换（不会 A→B→C 连锁）；
  · 词表变了，段缓存指纹必须变（否则旧音频还在用旧读音）→ table_hash()；
  · 词表存 work/polyphones.json，可导入导出（见 parse_all / export_text）。
"""
import hashlib
import json
import os
import re

import config

STORE = os.path.join(config.WORK_ROOT, 'polyphones.json')
MAX_ENTRIES = 5000

# 「载入示例」用：常见多音字词 + 安全的同音替换。
# 只作起点，用户应按自己的书稿增删（替换写法读起来是"错字"，但发音正确）。
EXAMPLE_ENTRIES = [
    # 行（hang2、háng）：
    {'word': '银行', 'say': '银航', 'note': 'háng（不是 xíng）'},
    {'word': '行长', 'say': '航长', 'note': 'háng（银行的行）'},
    {'word': '行业', 'say': '航业', 'note': 'háng'},
    {'word': '同行', 'say': '同航', 'note': 'hang2'},
    {'word': '内行', 'say': '内航', 'note': 'hang2'},
    {'word': '外行', 'say': '外航', 'note': 'hang2'},
    {'word': '行伍', 'say': '航伍', 'note': 'hang2'},
    {'word': '行话', 'say': '航话', 'note': 'hang2'},
    {'word': '行市', 'say': '航市', 'note': 'hang2'},
    {'word': '行距', 'say': '航距', 'note': 'hang2'},
    {'word': '排行', 'say': '排航', 'note': 'hang2'},
    {'word': '行情', 'say': '航情', 'note': 'hang2'},
    {'word': '行规', 'say': '航规', 'note': 'hang2'},
    {'word': '行书', 'say': '航书', 'note': 'hang2'},
    {'word': '商行', 'say': '商航', 'note': 'hang2'},
    {'word': '行辈', 'say': '航辈', 'note': 'hang2'},
    {'word': '行列', 'say': '航列', 'note': 'hang2'},
    {'word': '在行', 'say': '在航', 'note': 'hang2'},
    {'word': '行家', 'say': '航家', 'note': 'hang2'},
    # 重（chong2、chóng、zhong4、zhòng）：
    {'word': '重庆', 'say': '虫庆', 'note': 'chóng（不是 zhòng）'},
    {'word': '重复', 'say': '虫复', 'note': 'chóng'},
    {'word': '重来', 'say': '虫来', 'note': 'chóng'},
    {'word': '重要', 'say': '众要', 'note': 'zhòng'},
    {'word': '重量', 'say': '众量', 'note': 'zhòng'},
    {'word': '重新', 'say': '虫新', 'note': 'chong2'},
    {'word': '重播', 'say': '虫播', 'note': 'chong2'},
    {'word': '重逢', 'say': '虫逢', 'note': 'chong2'},
    {'word': '重围', 'say': '虫围', 'note': 'chong2'},
    {'word': '重做', 'say': '虫做', 'note': 'chong2'},
    {'word': '重写', 'say': '虫写', 'note': 'chong2'},
    {'word': '重申', 'say': '虫申', 'note': 'chong2'},
    {'word': '重印', 'say': '虫印', 'note': 'chong2'},
    {'word': '重组', 'say': '虫组', 'note': 'chong2'},
    {'word': '重启', 'say': '虫启', 'note': 'chong2'},
    {'word': '重建', 'say': '虫建', 'note': 'chong2'},
    {'word': '重修', 'say': '虫修', 'note': 'chong2'},
    {'word': '重塑', 'say': '虫塑', 'note': 'chong2'},
    {'word': '重述', 'say': '虫述', 'note': 'chong2'},
    {'word': '重奏', 'say': '虫奏', 'note': 'chong2'},
    {'word': '重整', 'say': '虫整', 'note': 'chong2'},
    {'word': '重心', 'say': '众心', 'note': 'zhong4'},
    {'word': '重用', 'say': '众用', 'note': 'zhong4'},
    {'word': '重任', 'say': '众任', 'note': 'zhong4'},
    {'word': '稳重', 'say': '稳众', 'note': 'zhong4'},
    {'word': '重伤', 'say': '众伤', 'note': 'zhong4'},
    {'word': '重兵', 'say': '众兵', 'note': 'zhong4'},
    {'word': '重赏', 'say': '众赏', 'note': 'zhong4'},
    {'word': '重罚', 'say': '众罚', 'note': 'zhong4'},
    {'word': '重望', 'say': '众望', 'note': 'zhong4'},
    {'word': '尊重', 'say': '尊众', 'note': 'zhong4'},
    {'word': '敬重', 'say': '敬众', 'note': 'zhong4'},
    {'word': '重视', 'say': '众视', 'note': 'zhong4'},
    {'word': '重在', 'say': '众在', 'note': 'zhong4'},
    {'word': '重仓', 'say': '众仓', 'note': 'zhong4'},
    {'word': '手重', 'say': '手众', 'note': 'zhong4'},
    # 长（chang2、cháng、zhang3、zhǎng）：
    {'word': '长大', 'say': '掌大', 'note': 'zhǎng'},
    {'word': '长辈', 'say': '掌辈', 'note': 'zhǎng'},
    {'word': '长度', 'say': '常度', 'note': 'cháng'},
    {'word': '成长', 'say': '成掌', 'note': 'zhang3'},
    {'word': '增长', 'say': '增掌', 'note': 'zhang3'},
    {'word': '生长', 'say': '生掌', 'note': 'zhang3'},
    {'word': '校长', 'say': '校掌', 'note': 'zhang3'},
    {'word': '部长', 'say': '部掌', 'note': 'zhang3'},
    {'word': '家长', 'say': '家掌', 'note': 'zhang3'},
    {'word': '队长', 'say': '队掌', 'note': 'zhang3'},
    {'word': '首长', 'say': '首掌', 'note': 'zhang3'},
    {'word': '市长', 'say': '市掌', 'note': 'zhang3'},
    {'word': '县长', 'say': '县掌', 'note': 'zhang3'},
    {'word': '长进', 'say': '掌进', 'note': 'zhang3'},
    {'word': '长高', 'say': '掌高', 'note': 'zhang3'},
    {'word': '长相', 'say': '掌相', 'note': 'zhang3'},
    {'word': '长脸', 'say': '掌脸', 'note': 'zhang3'},
    {'word': '长久', 'say': '常久', 'note': 'chang2'},
    {'word': '长期', 'say': '常期', 'note': 'chang2'},
    {'word': '长远', 'say': '常远', 'note': 'chang2'},
    {'word': '漫长', 'say': '漫常', 'note': 'chang2'},
    {'word': '特长', 'say': '特常', 'note': 'chang2'},
    {'word': '长跑', 'say': '常跑', 'note': 'chang2'},
    {'word': '长途', 'say': '常途', 'note': 'chang2'},
    {'word': '长短', 'say': '常短', 'note': 'chang2'},
    {'word': '长年', 'say': '常年', 'note': 'chang2'},
    # 乐（le4、yue4、yuè）：
    {'word': '音乐', 'say': '音月', 'note': 'yuè'},
    {'word': '乐器', 'say': '月器', 'note': 'yuè'},
    {'word': '快乐', 'say': '快勒', 'note': 'le4'},
    {'word': '乐观', 'say': '勒观', 'note': 'le4'},
    {'word': '乐意', 'say': '勒意', 'note': 'le4'},
    {'word': '乐园', 'say': '勒园', 'note': 'le4'},
    {'word': '乐趣', 'say': '勒趣', 'note': 'le4'},
    {'word': '安乐', 'say': '安勒', 'note': 'le4'},
    {'word': '乐曲', 'say': '月曲', 'note': 'yue4'},
    {'word': '乐谱', 'say': '月谱', 'note': 'yue4'},
    {'word': '乐队', 'say': '月队', 'note': 'yue4'},
    {'word': '民乐', 'say': '民月', 'note': 'yue4'},
    {'word': '声乐', 'say': '声月', 'note': 'yue4'},
    {'word': '器乐', 'say': '器月', 'note': 'yue4'},
    {'word': '奏乐', 'say': '奏月', 'note': 'yue4'},
    {'word': '管乐', 'say': '管月', 'note': 'yue4'},
    {'word': '弦乐', 'say': '弦月', 'note': 'yue4'},
    {'word': '配乐', 'say': '配月', 'note': 'yue4'},
    {'word': '乐理', 'say': '月理', 'note': 'yue4'},
    {'word': '乐手', 'say': '月手', 'note': 'yue4'},
    # 了（liǎo jiě）：
    {'word': '了解', 'say': '辽姐', 'note': 'liǎo jiě'},
    # 还（hai2、huan2、hái）：
    {'word': '还是', 'say': '孩是', 'note': 'hái'},
    {'word': '还有', 'say': '孩有', 'note': 'hai2'},
    {'word': '还好', 'say': '孩好', 'note': 'hai2'},
    {'word': '还没', 'say': '孩没', 'note': 'hai2'},
    {'word': '还早', 'say': '孩早', 'note': 'hai2'},
    {'word': '还款', 'say': '环款', 'note': 'huan2'},
    {'word': '还击', 'say': '环击', 'note': 'huan2'},
    {'word': '还乡', 'say': '环乡', 'note': 'huan2'},
    {'word': '还债', 'say': '环债', 'note': 'huan2'},
    {'word': '还手', 'say': '环手', 'note': 'huan2'},
    {'word': '还原', 'say': '环原', 'note': 'huan2'},
    {'word': '还俗', 'say': '环俗', 'note': 'huan2'},
    {'word': '还愿', 'say': '环愿', 'note': 'huan2'},
    {'word': '还本', 'say': '环本', 'note': 'huan2'},
    {'word': '还价', 'say': '环价', 'note': 'huan2'},
    {'word': '偿还', 'say': '偿环', 'note': 'huan2'},
    # 归（huán）：
    {'word': '归还', 'say': '规还', 'note': 'huán'},
    # 处（chu3、chu4、chù、chǔ）：
    {'word': '处理', 'say': '楚理', 'note': 'chǔ'},
    {'word': '到处', 'say': '到触', 'note': 'chù'},
    {'word': '相处', 'say': '相楚', 'note': 'chu3'},
    {'word': '处分', 'say': '楚分', 'note': 'chu3'},
    {'word': '处罚', 'say': '楚罚', 'note': 'chu3'},
    {'word': '处置', 'say': '楚置', 'note': 'chu3'},
    {'word': '处决', 'say': '楚决', 'note': 'chu3'},
    {'word': '处境', 'say': '楚境', 'note': 'chu3'},
    {'word': '处事', 'say': '楚事', 'note': 'chu3'},
    {'word': '处暑', 'say': '楚暑', 'note': 'chu3'},
    {'word': '处刑', 'say': '楚刑', 'note': 'chu3'},
    {'word': '处死', 'say': '楚死', 'note': 'chu3'},
    {'word': '处变', 'say': '楚变', 'note': 'chu3'},
    {'word': '处治', 'say': '楚治', 'note': 'chu3'},
    {'word': '好处', 'say': '好触', 'note': 'chu4'},
    {'word': '处所', 'say': '触所', 'note': 'chu4'},
    {'word': '住处', 'say': '住触', 'note': 'chu4'},
    {'word': '长处', 'say': '长触', 'note': 'chu4'},
    {'word': '短处', 'say': '短触', 'note': 'chu4'},
    {'word': '深处', 'say': '深触', 'note': 'chu4'},
    {'word': '出处', 'say': '出触', 'note': 'chu4'},
    {'word': '益处', 'say': '益触', 'note': 'chu4'},
    {'word': '痛处', 'say': '痛触', 'note': 'chu4'},
    {'word': '办事处', 'say': '办事触', 'note': 'chu4'},
    # 角（jué）：
    {'word': '角色', 'say': '脚色', 'note': 'jué'},
    # 觉（jiào、jué）：
    {'word': '觉得', 'say': '决得', 'note': 'jué'},
    {'word': '睡觉', 'say': '睡叫', 'note': 'jiào'},
    # 调（diào、tiáo）：
    {'word': '调查', 'say': '钓查', 'note': 'diào'},
    {'word': '调整', 'say': '条整', 'note': 'tiáo'},
    # 参（shen1、shēn）：
    {'word': '人参', 'say': '人申', 'note': 'shēn'},
    {'word': '海参', 'say': '海申', 'note': 'shen1'},
    {'word': '党参', 'say': '党申', 'note': 'shen1'},
    {'word': '沙参', 'say': '沙申', 'note': 'shen1'},
    {'word': '丹参', 'say': '丹申', 'note': 'shen1'},
    {'word': '参茸', 'say': '申茸', 'note': 'shen1'},
    {'word': '参汤', 'say': '申汤', 'note': 'shen1'},
    # 似（sì）：
    {'word': '似乎', 'say': '四乎', 'note': 'sì'},
    {'word': '相似', 'say': '相四', 'note': 'sì'},
    # 曾（céng）：
    {'word': '曾经', 'say': '层经', 'note': 'céng'},
    # 差（cha1、cha4、chai1、chā、chāi）：
    {'word': '差别', 'say': '插别', 'note': 'chā'},
    {'word': '出差', 'say': '出拆', 'note': 'chāi'},
    {'word': '差距', 'say': '插距', 'note': 'cha1'},
    {'word': '差额', 'say': '插额', 'note': 'cha1'},
    {'word': '差价', 'say': '插价', 'note': 'cha1'},
    {'word': '差错', 'say': '插错', 'note': 'cha1'},
    {'word': '差异', 'say': '插异', 'note': 'cha1'},
    {'word': '差值', 'say': '插值', 'note': 'cha1'},
    {'word': '偏差', 'say': '偏插', 'note': 'cha1'},
    {'word': '误差', 'say': '误插', 'note': 'cha1'},
    {'word': '反差', 'say': '反插', 'note': 'cha1'},
    {'word': '时差', 'say': '时插', 'note': 'cha1'},
    {'word': '温差', 'say': '温插', 'note': 'cha1'},
    {'word': '色差', 'say': '色插', 'note': 'cha1'},
    {'word': '视差', 'say': '视插', 'note': 'cha1'},
    {'word': '差劲', 'say': '岔劲', 'note': 'cha4'},
    {'word': '差生', 'say': '岔生', 'note': 'cha4'},
    {'word': '差不多', 'say': '岔不多', 'note': 'cha4'},
    {'word': '差遣', 'say': '拆遣', 'note': 'chai1'},
    {'word': '差使', 'say': '拆使', 'note': 'chai1'},
    {'word': '差役', 'say': '拆役', 'note': 'chai1'},
    {'word': '差人', 'say': '拆人', 'note': 'chai1'},
    # 数（shù、shǔ）：
    {'word': '数学', 'say': '术学', 'note': 'shù'},
    {'word': '数落', 'say': '鼠落', 'note': 'shǔ'},
    # 率（lv4、lǜ、shuai4、shuài）：
    {'word': '率领', 'say': '帅领', 'note': 'shuài'},
    {'word': '效率', 'say': '效律', 'note': 'lǜ'},
    {'word': '率先', 'say': '帅先', 'note': 'shuai4'},
    {'word': '统率', 'say': '统帅', 'note': 'shuai4'},
    {'word': '坦率', 'say': '坦帅', 'note': 'shuai4'},
    {'word': '直率', 'say': '直帅', 'note': 'shuai4'},
    {'word': '轻率', 'say': '轻帅', 'note': 'shuai4'},
    {'word': '草率', 'say': '草帅', 'note': 'shuai4'},
    {'word': '率真', 'say': '帅真', 'note': 'shuai4'},
    {'word': '率性', 'say': '帅性', 'note': 'shuai4'},
    {'word': '心率', 'say': '心虑', 'note': 'lv4'},
    {'word': '频率', 'say': '频虑', 'note': 'lv4'},
    {'word': '利率', 'say': '利虑', 'note': 'lv4'},
    {'word': '概率', 'say': '概虑', 'note': 'lv4'},
    {'word': '税率', 'say': '税虑', 'note': 'lv4'},
    {'word': '胜率', 'say': '胜虑', 'note': 'lv4'},
    # 露（lòu、lù）：
    {'word': '暴露', 'say': '暴路', 'note': 'lù'},
    {'word': '露脸', 'say': '漏脸', 'note': 'lòu'},
    # 弹（dàn、tán）：
    {'word': '弹琴', 'say': '谈琴', 'note': 'tán'},
    {'word': '子弹', 'say': '子蛋', 'note': 'dàn'},
    # 折（zhé）：
    {'word': '折断', 'say': '哲断', 'note': 'zhé'},
    # 吓（hè、xià）：
    {'word': '恐吓', 'say': '恐赫', 'note': 'hè'},
    {'word': '吓唬', 'say': '下唬', 'note': 'xià'},
    # 间（jiàn、jiān）：
    {'word': '中间', 'say': '中坚', 'note': 'jiān'},
    {'word': '间隔', 'say': '见隔', 'note': 'jiàn'},
    # 系（ji4、jì、xì）：
    {'word': '关系', 'say': '关戏', 'note': 'xì'},
    {'word': '系鞋带', 'say': '记鞋带', 'note': 'jì'},
    {'word': '系扣', 'say': '记扣', 'note': 'ji4'},
    {'word': '系上', 'say': '记上', 'note': 'ji4'},
    # 传（chuán、zhuan4、zhuàn）：
    {'word': '上传', 'say': '上船', 'note': 'chuán'},
    {'word': '传记', 'say': '赚记', 'note': 'zhuàn'},
    {'word': '自传', 'say': '自赚', 'note': 'zhuan4'},
    {'word': '外传', 'say': '外赚', 'note': 'zhuan4'},
    {'word': '列传', 'say': '列赚', 'note': 'zhuan4'},
    {'word': '经传', 'say': '经赚', 'note': 'zhuan4'},
    {'word': '小传', 'say': '小赚', 'note': 'zhuan4'},
    {'word': '别传', 'say': '别赚', 'note': 'zhuan4'},
    {'word': '正传', 'say': '正赚', 'note': 'zhuan4'},
    # 尽（jìn、jǐn）：
    {'word': '尽量', 'say': '紧量', 'note': 'jǐn'},
    {'word': '尽力', 'say': '进力', 'note': 'jìn'},
    # 量（liàng、liáng）：
    {'word': '测量', 'say': '测良', 'note': 'liáng'},
    {'word': '量力', 'say': '亮力', 'note': 'liàng'},
    # 假（jià、jiǎ）：
    {'word': '假期', 'say': '架期', 'note': 'jià'},
    {'word': '真假', 'say': '真甲', 'note': 'jiǎ'},
    # 卡（qiǎ）：
    {'word': '关卡', 'say': '关掐', 'note': 'qiǎ'},
    # 模（mó）：
    {'word': '模型', 'say': '摩型', 'note': 'mó'},
    # 燕（yàn、yān）：
    {'word': '燕京', 'say': '烟京', 'note': 'yān'},
    {'word': '燕子', 'say': '艳子', 'note': 'yàn'},
    # 炮（páo）：
    {'word': '炮制', 'say': '泡制', 'note': 'páo'},
    # 载（zài、zǎi）：
    {'word': '装载', 'say': '装再', 'note': 'zài'},
    {'word': '记载', 'say': '记在', 'note': 'zǎi'},
    # 教（jiào、jiāo）：
    {'word': '教书', 'say': '交书', 'note': 'jiāo'},
    {'word': '教育', 'say': '叫育', 'note': 'jiào'},
    # 冠（guan4、guàn、guān）：
    {'word': '冠冕', 'say': '关冕', 'note': 'guān'},
    {'word': '冠军', 'say': '灌军', 'note': 'guàn'},
    {'word': '夺冠', 'say': '夺灌', 'note': 'guan4'},
    # 着（zhuo2、zhuó、zháo）：
    {'word': '着火', 'say': '招火', 'note': 'zháo'},
    {'word': '穿着', 'say': '穿卓', 'note': 'zhuó'},
    {'word': '着装', 'say': '酌装', 'note': 'zhuo2'},
    {'word': '着力', 'say': '酌力', 'note': 'zhuo2'},
    {'word': '着眼', 'say': '酌眼', 'note': 'zhuo2'},
    {'word': '着手', 'say': '酌手', 'note': 'zhuo2'},
    {'word': '着落', 'say': '酌落', 'note': 'zhuo2'},
    {'word': '附着', 'say': '附酌', 'note': 'zhuo2'},
    {'word': '衣着', 'say': '衣酌', 'note': 'zhuo2'},
    {'word': '着色', 'say': '酌色', 'note': 'zhuo2'},
    {'word': '着陆', 'say': '酌陆', 'note': 'zhuo2'},
    # 为（wei2、wei4）：
    {'word': '成为', 'say': '成维', 'note': 'wei2'},
    {'word': '行为', 'say': '行维', 'note': 'wei2'},
    {'word': '为人', 'say': '维人', 'note': 'wei2'},
    {'word': '为难', 'say': '维难', 'note': 'wei2'},
    {'word': '为伍', 'say': '维伍', 'note': 'wei2'},
    {'word': '为害', 'say': '维害', 'note': 'wei2'},
    {'word': '身为', 'say': '身维', 'note': 'wei2'},
    {'word': '认为', 'say': '认维', 'note': 'wei2'},
    {'word': '视为', 'say': '视维', 'note': 'wei2'},
    {'word': '称为', 'say': '称维', 'note': 'wei2'},
    {'word': '沦为', 'say': '沦维', 'note': 'wei2'},
    {'word': '为期', 'say': '维期', 'note': 'wei2'},
    {'word': '为奴', 'say': '维奴', 'note': 'wei2'},
    {'word': '为了', 'say': '位了', 'note': 'wei4'},
    {'word': '因为', 'say': '因位', 'note': 'wei4'},
    {'word': '为何', 'say': '位何', 'note': 'wei4'},
    {'word': '为民', 'say': '位民', 'note': 'wei4'},
    {'word': '为主', 'say': '位主', 'note': 'wei4'},
    {'word': '为此', 'say': '位此', 'note': 'wei4'},
    {'word': '为我', 'say': '位我', 'note': 'wei4'},
    # 少（shao4）：
    {'word': '少年', 'say': '哨年', 'note': 'shao4'},
    {'word': '少爷', 'say': '哨爷', 'note': 'shao4'},
    {'word': '少壮', 'say': '哨壮', 'note': 'shao4'},
    {'word': '少男', 'say': '哨男', 'note': 'shao4'},
    {'word': '少女', 'say': '哨女', 'note': 'shao4'},
    # 没（mo4）：
    {'word': '淹没', 'say': '淹默', 'note': 'mo4'},
    {'word': '埋没', 'say': '埋默', 'note': 'mo4'},
    {'word': '沉没', 'say': '沉默', 'note': 'mo4'},
    {'word': '没落', 'say': '默落', 'note': 'mo4'},
    {'word': '没收', 'say': '默收', 'note': 'mo4'},
    {'word': '隐没', 'say': '隐默', 'note': 'mo4'},
    {'word': '吞没', 'say': '吞默', 'note': 'mo4'},
    {'word': '湮没', 'say': '湮默', 'note': 'mo4'},
    # 会（kuai4）：
    {'word': '会计', 'say': '快计', 'note': 'kuai4'},
    # 朝（zhao1）：
    {'word': '朝阳', 'say': '招阳', 'note': 'zhao1'},
    {'word': '朝气', 'say': '招气', 'note': 'zhao1'},
    {'word': '朝霞', 'say': '招霞', 'note': 'zhao1'},
    {'word': '今朝', 'say': '今招', 'note': 'zhao1'},
    {'word': '朝夕', 'say': '招夕', 'note': 'zhao1'},
    {'word': '朝露', 'say': '招露', 'note': 'zhao1'},
    {'word': '朝晖', 'say': '招晖', 'note': 'zhao1'},
    # 盛（cheng2）：
    {'word': '盛饭', 'say': '成饭', 'note': 'cheng2'},
    {'word': '盛满', 'say': '成满', 'note': 'cheng2'},
    {'word': '盛菜', 'say': '成菜', 'note': 'cheng2'},
    {'word': '盛器', 'say': '成器', 'note': 'cheng2'},
    # 宿（xiu3、xiu4）：
    {'word': '一宿', 'say': '一朽', 'note': 'xiu3'},
    {'word': '整宿', 'say': '整朽', 'note': 'xiu3'},
    {'word': '半宿', 'say': '半朽', 'note': 'xiu3'},
    {'word': '星宿', 'say': '星秀', 'note': 'xiu4'},
    # 磨（mo4）：
    {'word': '石磨', 'say': '石末', 'note': 'mo4'},
    {'word': '磨坊', 'say': '末坊', 'note': 'mo4'},
    {'word': '电磨', 'say': '电末', 'note': 'mo4'},
    {'word': '推磨', 'say': '推末', 'note': 'mo4'},
    {'word': '磨面', 'say': '末面', 'note': 'mo4'},
    # 薄（bao2、bo2）：
    {'word': '薄饼', 'say': '雹饼', 'note': 'bao2'},
    {'word': '薄纸', 'say': '雹纸', 'note': 'bao2'},
    {'word': '薄厚', 'say': '雹厚', 'note': 'bao2'},
    {'word': '薄片', 'say': '雹片', 'note': 'bao2'},
    {'word': '薄弱', 'say': '勃弱', 'note': 'bo2'},
    {'word': '薄暮', 'say': '勃暮', 'note': 'bo2'},
    {'word': '薄利', 'say': '勃利', 'note': 'bo2'},
    {'word': '薄田', 'say': '勃田', 'note': 'bo2'},
    {'word': '薄雾', 'say': '勃雾', 'note': 'bo2'},
    {'word': '单薄', 'say': '单勃', 'note': 'bo2'},
    {'word': '薄酒', 'say': '勃酒', 'note': 'bo2'},
    {'word': '薄命', 'say': '勃命', 'note': 'bo2'},
    # 恶（wu4）：
    {'word': '厌恶', 'say': '厌务', 'note': 'wu4'},
    {'word': '好恶', 'say': '好务', 'note': 'wu4'},
    {'word': '憎恶', 'say': '憎务', 'note': 'wu4'},
    {'word': '嫌恶', 'say': '嫌务', 'note': 'wu4'},
    # 佛（fu2）：
    {'word': '仿佛', 'say': '仿伏', 'note': 'fu2'},
    # 泊（po1）：
    {'word': '湖泊', 'say': '湖坡', 'note': 'po1'},
    {'word': '水泊', 'say': '水坡', 'note': 'po1'},
    {'word': '血泊', 'say': '血坡', 'note': 'po1'},
    # 降（xiang2）：
    {'word': '投降', 'say': '投详', 'note': 'xiang2'},
    {'word': '降伏', 'say': '详伏', 'note': 'xiang2'},
    {'word': '降服', 'say': '详服', 'note': 'xiang2'},
    {'word': '招降', 'say': '招详', 'note': 'xiang2'},
    {'word': '降将', 'say': '详将', 'note': 'xiang2'},
    {'word': '诱降', 'say': '诱详', 'note': 'xiang2'},
    # 翘（qiao2、qiao4）：
    {'word': '翘首', 'say': '桥首', 'note': 'qiao2'},
    {'word': '翘楚', 'say': '桥楚', 'note': 'qiao2'},
    {'word': '翘望', 'say': '桥望', 'note': 'qiao2'},
    {'word': '翘尾巴', 'say': '窍尾巴', 'note': 'qiao4'},
    # 中（zhong4）：
    {'word': '猜中', 'say': '猜众', 'note': 'zhong4'},
    {'word': '中毒', 'say': '众毒', 'note': 'zhong4'},
    {'word': '中奖', 'say': '众奖', 'note': 'zhong4'},
    {'word': '中计', 'say': '众计', 'note': 'zhong4'},
    {'word': '中弹', 'say': '众弹', 'note': 'zhong4'},
    {'word': '中靶', 'say': '众靶', 'note': 'zhong4'},
    {'word': '中签', 'say': '众签', 'note': 'zhong4'},
    {'word': '中枪', 'say': '众枪', 'note': 'zhong4'},
    {'word': '击中', 'say': '击众', 'note': 'zhong4'},
    {'word': '打中', 'say': '打众', 'note': 'zhong4'},
    {'word': '看中', 'say': '看众', 'note': 'zhong4'},
    {'word': '选中', 'say': '选众', 'note': 'zhong4'},
    # 曲（qu3）：
    {'word': '歌曲', 'say': '歌取', 'note': 'qu3'},
    {'word': '曲调', 'say': '取调', 'note': 'qu3'},
    {'word': '戏曲', 'say': '戏取', 'note': 'qu3'},
    {'word': '曲谱', 'say': '取谱', 'note': 'qu3'},
    {'word': '小曲', 'say': '小取', 'note': 'qu3'},
    # 的（di2）：
    {'word': '的确', 'say': '敌确', 'note': 'di2'},
    # 血（xie3）：
    {'word': '流血', 'say': '流写', 'note': 'xie3'},
    {'word': '鸡血', 'say': '鸡写', 'note': 'xie3'},
    {'word': '出血', 'say': '出写', 'note': 'xie3'},
    {'word': '吐血', 'say': '吐写', 'note': 'xie3'},
    # 分（fen4）：
    {'word': '分外', 'say': '奋外', 'note': 'fen4'},
    {'word': '分内', 'say': '奋内', 'note': 'fen4'},
    {'word': '本分', 'say': '本奋', 'note': 'fen4'},
    {'word': '水分', 'say': '水奋', 'note': 'fen4'},
    {'word': '分量', 'say': '奋量', 'note': 'fen4'},
    # 种（zhong4）：
    {'word': '种地', 'say': '仲地', 'note': 'zhong4'},
    {'word': '种花', 'say': '仲花', 'note': 'zhong4'},
    {'word': '种菜', 'say': '仲菜', 'note': 'zhong4'},
    {'word': '种树', 'say': '仲树', 'note': 'zhong4'},
    {'word': '耕种', 'say': '耕仲', 'note': 'zhong4'},
    {'word': '种植', 'say': '仲植', 'note': 'zhong4'},
    # 都（du1）：
    {'word': '成都', 'say': '成督', 'note': 'du1'},
    {'word': '都市', 'say': '督市', 'note': 'du1'},
    {'word': '首都', 'say': '首督', 'note': 'du1'},
    {'word': '都城', 'say': '督城', 'note': 'du1'},
    {'word': '古都', 'say': '古督', 'note': 'du1'},
    # 观（guan4）：
    {'word': '道观', 'say': '道惯', 'note': 'guan4'},
    # 藏（zang4）：
    {'word': '宝藏', 'say': '宝葬', 'note': 'zang4'},
    {'word': '西藏', 'say': '西葬', 'note': 'zang4'},
    {'word': '藏历', 'say': '葬历', 'note': 'zang4'},
    {'word': '藏蓝', 'say': '葬蓝', 'note': 'zang4'},
    # 说（shui4）：
    {'word': '游说', 'say': '游税', 'note': 'shui4'},
    {'word': '说客', 'say': '税客', 'note': 'shui4'},
    # 供（gong1、gong4）：
    {'word': '供给', 'say': '公给', 'note': 'gong1'},
    {'word': '供应', 'say': '公应', 'note': 'gong1'},
    {'word': '供不应求', 'say': '公不应求', 'note': 'gong1'},
    {'word': '口供', 'say': '口共', 'note': 'gong4'},
    {'word': '供认', 'say': '共认', 'note': 'gong4'},
    {'word': '供品', 'say': '共品', 'note': 'gong4'},
    {'word': '上供', 'say': '上共', 'note': 'gong4'},
    {'word': '招供', 'say': '招共', 'note': 'gong4'},
]

# 「例外词」预置：配合"单字规则"用。
# 例如规则写 `地→的`（把所有"地"都读成 de），就必须把下面这些读 dì 的词排除掉，
# 否则「地方」会变成「的方」。按钮一次载入，之后可自行增删。
EXCEPTION_PRESETS = {
    '地': [
        '土地', '地方', '地区', '地球', '地址', '地铁', '地图', '地下', '地板', '地毯',
        '草地', '大地', '场地', '基地', '阵地', '外地', '本地', '当地', '各地', '遍地',
        '陆地', '高地', '地面', '地产', '地主', '地壳', '地雷', '地狱', '地道', '地步',
        '境地', '余地', '盆地', '田地', '耕地', '荒地', '湿地', '领地', '驻地', '营地',
        '目的地', '所在地', '根据地', '地段', '地带', '地窖', '地基', '地貌', '地势', '地摊',
        '地质', '地形', '地标', '地缘', '地宫', '地牢', '地皮', '坟地', '墓地', '林地',
        '山地', '沙地', '雪地', '就地', '腹地', '属地', '要地', '重地', '禁地', '地心',
        '地轴', '地磁', '地幔', '地契', '地租', '地界', '地气', '种地', '顶天立地', '欢天喜地',
        '落地', '划地',
    ],
    '得': [
        '得到', '得意', '值得', '获得', '取得', '觉得', '记得', '懂得', '晓得', '认得',
        '舍得', '免得', '使得', '显得', '难得', '心得', '得罪', '得力', '得失', '得益',
        '博得', '赢得', '求得', '不由得', '怪不得', '舍不得', '只得', '自得', '不得', '了得',
        '省得', '乐得', '得知', '得悉', '得逞', '得当', '得胜', '得体', '得宜', '得势',
        '得志', '得道', '得手', '得救', '得宠', '得法', '非得', '总得', '就得', '得亏',
        '得劲',
    ],
    '行': [
        '内行', '同行', '商行', '在行', '外行', '排行', '行业', '行书', '行伍', '行列',
        '行家', '行市', '行情', '行规', '行话', '行距', '行辈', '行长', '银行',
    ],
    '重': [
        '尊重', '手重', '敬重', '稳重', '重仓', '重任', '重伤', '重修', '重做', '重兵',
        '重写', '重印', '重启', '重围', '重在', '重塑', '重复', '重奏', '重庆', '重建',
        '重心', '重播', '重整', '重新', '重望', '重来', '重用', '重申', '重组', '重罚',
        '重要', '重视', '重赏', '重述', '重逢', '重量',
    ],
    '长': [
        '县长', '增长', '家长', '市长', '成长', '校长', '漫长', '特长', '生长', '部长',
        '长久', '长大', '长年', '长度', '长期', '长相', '长短', '长脸', '长跑', '长辈',
        '长进', '长远', '长途', '长高', '队长', '首长',
    ],
    '乐': [
        '乐器', '乐园', '乐意', '乐手', '乐曲', '乐理', '乐观', '乐谱', '乐趣', '乐队',
        '器乐', '声乐', '奏乐', '安乐', '弦乐', '快乐', '民乐', '管乐', '配乐', '音乐',
    ],
    '了': [
        '了解',
    ],
    '还': [
        '偿还', '还乡', '还价', '还俗', '还债', '还击', '还原', '还好', '还愿', '还手',
        '还早', '还是', '还有', '还本', '还款', '还没',
    ],
    '归': [
        '归还',
    ],
    '处': [
        '住处', '出处', '到处', '办事处', '处事', '处决', '处分', '处刑', '处变', '处境',
        '处所', '处暑', '处死', '处治', '处理', '处罚', '处置', '好处', '深处', '痛处',
        '益处', '相处', '短处', '长处',
    ],
    '角': [
        '角色',
    ],
    '觉': [
        '睡觉', '觉得',
    ],
    '调': [
        '调整', '调查',
    ],
    '参': [
        '丹参', '人参', '党参', '参汤', '参茸', '沙参', '海参',
    ],
    '似': [
        '似乎', '相似',
    ],
    '曾': [
        '曾经',
    ],
    '差': [
        '偏差', '出差', '反差', '差不多', '差人', '差价', '差使', '差值', '差别', '差劲',
        '差异', '差役', '差生', '差距', '差遣', '差错', '差额', '时差', '温差', '色差',
        '视差', '误差',
    ],
    '数': [
        '数学', '数落',
    ],
    '率': [
        '利率', '坦率', '心率', '效率', '概率', '率先', '率性', '率真', '率领', '直率',
        '税率', '统率', '胜率', '草率', '轻率', '频率',
    ],
    '露': [
        '暴露', '露脸',
    ],
    '弹': [
        '子弹', '弹琴',
    ],
    '折': [
        '折断',
    ],
    '吓': [
        '吓唬', '恐吓',
    ],
    '间': [
        '中间', '间隔',
    ],
    '系': [
        '关系', '系上', '系扣', '系鞋带',
    ],
    '传': [
        '上传', '传记', '列传', '别传', '外传', '小传', '正传', '经传', '自传',
    ],
    '尽': [
        '尽力', '尽量',
    ],
    '量': [
        '测量', '量力',
    ],
    '假': [
        '假期', '真假',
    ],
    '卡': [
        '关卡',
    ],
    '模': [
        '模型',
    ],
    '燕': [
        '燕京', '燕子',
    ],
    '炮': [
        '炮制',
    ],
    '载': [
        '装载', '记载',
    ],
    '教': [
        '教书', '教育',
    ],
    '冠': [
        '冠冕', '冠军', '夺冠',
    ],
    '着': [
        '着力', '着手', '着火', '着眼', '着色', '着落', '着装', '着陆', '穿着', '衣着',
        '附着',
    ],
    '为': [
        '为主', '为了', '为人', '为伍', '为何', '为奴', '为害', '为我', '为期', '为此',
        '为民', '为难', '因为', '成为', '沦为', '称为', '行为', '视为', '认为', '身为',
    ],
    '少': [
        '少壮', '少女', '少年', '少爷', '少男',
    ],
    '没': [
        '吞没', '埋没', '沉没', '没收', '没落', '淹没', '湮没', '隐没',
    ],
    '会': [
        '会计',
    ],
    '朝': [
        '今朝', '朝夕', '朝晖', '朝气', '朝阳', '朝霞', '朝露',
    ],
    '盛': [
        '盛器', '盛满', '盛菜', '盛饭',
    ],
    '宿': [
        '一宿', '半宿', '整宿', '星宿',
    ],
    '磨': [
        '推磨', '电磨', '石磨', '磨坊', '磨面',
    ],
    '薄': [
        '单薄', '薄利', '薄厚', '薄命', '薄弱', '薄暮', '薄片', '薄田', '薄纸', '薄酒',
        '薄雾', '薄饼',
    ],
    '恶': [
        '厌恶', '好恶', '嫌恶', '憎恶',
    ],
    '佛': [
        '仿佛',
    ],
    '泊': [
        '水泊', '湖泊', '血泊',
    ],
    '降': [
        '投降', '招降', '诱降', '降伏', '降将', '降服',
    ],
    '翘': [
        '翘尾巴', '翘望', '翘楚', '翘首',
    ],
    '中': [
        '中奖', '中弹', '中枪', '中毒', '中签', '中计', '中靶', '击中', '打中', '猜中',
        '看中', '选中',
    ],
    '曲': [
        '小曲', '戏曲', '曲调', '曲谱', '歌曲',
    ],
    '的': [
        '的确',
    ],
    '血': [
        '出血', '吐血', '流血', '鸡血',
    ],
    '分': [
        '分内', '分外', '分量', '本分', '水分',
    ],
    '种': [
        '种地', '种树', '种植', '种花', '种菜', '耕种',
    ],
    '都': [
        '古都', '成都', '都城', '都市', '首都',
    ],
    '观': [
        '道观',
    ],
    '藏': [
        '宝藏', '藏历', '藏蓝', '西藏',
    ],
    '说': [
        '游说', '说客',
    ],
    '供': [
        '上供', '供不应求', '供品', '供应', '供给', '供认', '口供', '招供',
    ],
}

# ── 自动清理预置例外：去掉"已经是规则"的词 ──────────────────────────
# 为什么：例外优先级高于规则，一个词若同时出现在 EXAMPLE_ENTRIES 和
# EXCEPTION_PRESETS 里，规则永远不会生效（表现为"被识别两次、却什么都没改"）。
# 这里在模块加载时按「规则优先」剔除，两个清单从此不会互相打架；
# 以后往任一清单里加词，也不需要再手工比对。
_RULE_WORDS = {e['word'] for e in EXAMPLE_ENTRIES}
EXCEPTION_PRESETS = {
    ch: [w for w in words if w not in _RULE_WORDS]
    for ch, words in EXCEPTION_PRESETS.items()
}
EXCEPTION_PRESETS = {ch: ws for ch, ws in EXCEPTION_PRESETS.items() if ws}


def preset_exceptions(char):
    """某字对应的预置例外词（只返回列表，不落盘）。"""
    return list(EXCEPTION_PRESETS.get(char) or [])


def _clean(s):
    return re.sub(r'\s+', '', str(s or '')).strip()


def normalize(entries):
    """去重（按 word）、丢掉空项、限制条数；word 与 say 相同视为无效。"""
    out, seen = [], set()
    for e in entries or []:
        if not isinstance(e, dict):
            continue
        w = _clean(e.get('word'))
        s = _clean(e.get('say'))
        if not w or not s or w == s:
            continue
        if w in seen:
            continue
        seen.add(w)
        out.append({
            'word': w[:20],
            'say': s[:40],
            'enabled': bool(e.get('enabled', True)),
            'note': str(e.get('note') or '')[:60],
        })
        if len(out) >= MAX_ENTRIES:
            break
    return out


def normalize_protect(protect):
    """例外词归一化：接受字符串 / {word, note, enabled}，去重、丢空项、限制条数。"""
    out, seen = [], set()
    for it in protect or []:
        if isinstance(it, str):
            w, note, en = it, '', True
        elif isinstance(it, dict):
            w = _clean(it.get('word'))
            note = str(it.get('note') or '')[:60]
            en = bool(it.get('enabled', True))
        else:
            continue
        w = _clean(w)
        if not w or w in seen:
            continue
        seen.add(w)
        out.append({'word': w[:20], 'note': note, 'enabled': en})
        if len(out) >= MAX_ENTRIES:
            break
    return out


def load_all():
    """同时读规则（entries）与例外（protect），兼容旧文件。"""
    data = {'version': 2, 'entries': [], 'protect': []}
    if not os.path.isfile(STORE):
        return data
    try:
        with open(STORE, encoding='utf-8') as f:
            d = json.load(f)
    except (OSError, ValueError):
        return data
    if isinstance(d, list):
        data['entries'] = normalize(d)
    elif isinstance(d, dict):
        data['entries'] = normalize(d.get('entries'))
        data['protect'] = normalize_protect(d.get('protect'))
    return data


def dedupe(entries, protect):
    """同一个词不允许同时出现在「规则」和「例外」里（精确同词时以规则为准）。

    为什么：例外优先级高于规则，一个词若两边都有，规则永远不会生效，
    表现为"这个词被识别了两次、但什么都没改"。例外只应放**规则覆盖不到**的词
    （例如有单字规则 地→的 时，把 土地/地方 放进例外）。
    """
    names = {e['word'] for e in entries}
    keep = [p for p in protect if p['word'] not in names]
    return keep, len(protect) - len(keep)


def _auto_presets(entries, protect):
    """给"单字规则"自动补上该字的预置例外词。

    单字规则（如 地→的）是全文替换，如果没有例外，`地方` 就会变成 `的方`。
    这里在保存时兜底：只要存在单字规则，就把该字的预置例外一次性补齐
    （用户手工删掉也没关系，下次保存会再补；想禁用某条就把它改成停用）。
    """
    have = {p['word'] for p in protect}
    rules = {e['word'] for e in entries}
    added = 0
    for e in entries:
        w = e['word']
        if len(w) != 1 or w not in EXCEPTION_PRESETS:
            continue
        for pw in EXCEPTION_PRESETS[w]:
            if pw not in have and pw not in rules:
                protect.append({'word': pw, 'note': '单字规则自动例外', 'enabled': True})
                have.add(pw)
                added += 1
    return protect, added


def save(entries, protect=None):
    """保存词表，返回 (规则, 例外, 丢弃的重复例外数, 自动补的例外数)。

    保存时做两件事：
      · 去重：与规则同名的例外丢弃（例外会赢、规则永远不生效）；
      · 兜底：出现单字规则（地→的）时，自动补该字的预置例外词，防止「地方」→「的方」。
    """
    ents = normalize(entries)
    if protect is None:
        protect = load_all()['protect']
    prots = normalize_protect(protect)
    prots, dropped = dedupe(ents, prots)
    prots, added = _auto_presets(ents, prots)
    os.makedirs(os.path.dirname(STORE), exist_ok=True)
    tmp = STORE + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump({'version': 2, 'entries': ents, 'protect': prots},
                  f, ensure_ascii=False, indent=1)
    os.replace(tmp, STORE)
    return ents, prots, dropped, added


def table(entries=None):
    """生效的规则 {word: say}（只取 enabled）。"""
    ents = load_all()['entries'] if entries is None else normalize(entries)
    return {e['word']: e['say'] for e in ents if e['enabled']}


def protect_set(protect=None):
    """生效的例外词集合（只取 enabled）。"""
    prots = load_all()['protect'] if protect is None else normalize_protect(protect)
    return {p['word'] for p in prots if p['enabled']}


def table_hash(entries=None, protect=None):
    """词表指纹：参与段缓存键，任一列表变了旧段必须重做。

    entries/protect 可以传列表，也可以直接传已归一化的 dict/set。
    """
    if isinstance(entries, dict):
        t = {k: v for k, v in entries.items() if k and v}
    else:
        t = table(entries)
    if protect is None:
        p = protect_set()
    elif isinstance(protect, (set, frozenset)):
        p = set(protect)
    else:
        p = protect_set(protect)
    if not t and not p:
        return 'none'
    raw = ('|'.join(f'{k}={v}' for k, v in sorted(t.items()))
           + '||' + ','.join(sorted(p)))
    return hashlib.md5(raw.encode('utf-8')).hexdigest()[:8]


def compile_table(*tables):
    """把规则键与例外词合成一个正则，按长度倒序 → 长词优先。"""
    words = set()
    for t in tables:
        words.update(t)
    words = sorted(words, key=len, reverse=True)
    if not words:
        return None
    return re.compile('|'.join(re.escape(w) for w in words))


def apply(text, t=None, protect=None, counter=None, protected_counter=None):
    """按「例外优先 → 规则替换」处理文本。返回 (新文本, 替换次数)。

    三条规则：
      1. 例外命中的词**原样保留**，并且能挡住里面更短的规则词
         （例：例外有"银行"、规则有"行"，"银行"不会被拆开替换）；
      2. 其余命中规则的 → 换成同音写法；
      3. 只扫一遍（re.sub 不会对替换结果再匹配），所以 A→B、B→C 不会连锁。
    """
    if not text:
        return text, 0
    t = table() if t is None else t
    p = protect_set() if protect is None else set(protect)
    if not t and not p:
        return text, 0
    pat = compile_table(t, p)
    if pat is None:
        return text, 0
    hits = [0]

    def _rep(m):
        w = m.group(0)
        if w in p:                       # 例外优先：原样保留
            if protected_counter is not None:
                protected_counter[w] = protected_counter.get(w, 0) + 1
            return w
        hits[0] += 1
        if counter is not None:
            counter[w] = counter.get(w, 0) + 1
        return t[w]

    return pat.sub(_rep, text), hits[0]


# ---------------------------------------------------------------- 导入 / 导出
# 文本格式（导出与导入同一套，导出的文件改完可以直接导回）：
#   词=替换          规则：朗读时把「词」换成同音写法「替换」
#   词               例外：命中后原样保留，不被任何规则改动
#   行首加 -         这一条停用（先留着，以后再打开）
#   # 之后           备注，不参与匹配
# 也接受 JSON：{"entries": [...], "protect": [...]} 或旧版的规则数组 / {词: 替换}。
def _parse_line(line):
    enabled = True
    if line.startswith('-'):
        enabled, line = False, line[1:].strip()
    body, _, note = line.partition('#')
    body, note = body.strip(), note.strip()
    item = {'enabled': enabled, 'note': note[:60]}
    for sep in ('=', ',', '，'):
        if sep in body:
            item['word'], item['say'] = body.split(sep, 1)
            item['say'] = item['say'].strip()
            return item
    item['word'] = body
    return item


def parse_all(raw, fmt='auto'):
    """解析导入内容，返回 {'entries': 规则, 'protect': 例外}（格式见上方说明）。"""
    raw = (raw or '').strip()
    empty = {'entries': [], 'protect': []}
    if not raw:
        return empty
    if fmt == 'auto':
        fmt = 'json' if raw[:1] in '[{' else 'text'
    if fmt == 'json':
        try:
            d = json.loads(raw)
        except ValueError:
            return empty
        if isinstance(d, dict):
            ents = d.get('entries')
            if ents is None and 'protect' not in d:
                ents = [{'word': k, 'say': v} for k, v in d.items()]
            return {'entries': normalize(ents), 'protect': normalize_protect(d.get('protect'))}
        if isinstance(d, list):
            return {'entries': normalize(d), 'protect': []}
        return empty
    rules, words = [], []
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith('#') or line.startswith('//'):
            continue
        item = _parse_line(line)
        (rules if 'say' in item else words).append(item)
    return {'entries': normalize(rules), 'protect': normalize_protect(words)}


def _one_line(note):
    return note.replace('\t', ' ').replace('\n', ' ').strip()


def export_text(entries=None, protect=None):
    """导出为可原样导回的文本（格式见上方说明）。"""
    ents = load_all()['entries'] if entries is None else normalize(entries)
    prots = load_all()['protect'] if protect is None else normalize_protect(protect)
    lines = [
        '# 多音字词表（改完可以直接导回）',
        '# 规则：词=替换写法（朗读时替换，只影响发音）',
        '# 例外：只写词（命中后原样保留，优先于规则）',
        '# 行首加 - 表示停用；# 后面是备注',
        '# ---- 规则 ----',
    ]
    for e in ents:
        note = f'\t# {_one_line(e["note"])}' if e.get('note') else ''
        lines.append(f'{"" if e["enabled"] else "-"}{e["word"]}={e["say"]}{note}')
    lines.append('# ---- 例外 ----')
    for p in prots:
        note = f'\t# {_one_line(p["note"])}' if p.get('note') else ''
        lines.append(f'{"" if p["enabled"] else "-"}{p["word"]}{note}')
    return '\n'.join(lines) + '\n'
