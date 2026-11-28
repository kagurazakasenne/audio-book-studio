# 更新记录

本仓库是 [ste1lifex/audiobook-tool](https://github.com/ste1lifex/audiobook-tool) 的 fork。
每条只写「改了什么」，细节与实现理由见 [README 的「相对原版改了什么」](README.md#相对原版改了什么)。

## 2026-11-28 · 界面与工作流重做 + 试听一句话（首个 fork 版本）

**命名**
- 项目改名为 **`audio-book-studio`**（中文「有声书工坊」），与上游的功能集区分；fork 关系与 MIT 署名不变。
  改名用 `gh repo fork --fork-name` 即可，或在 Settings 里改（fork 关系保留，旧地址自动跳转）。
- 发行包不再沿用上游的「便携版 / lite / full」，改为 **一键包**（`-ready`，内置 Python/依赖/ffmpeg/声纹模型，
  只差 TTS 权重）与 **完整包**（`-complete`，含权重）。打包参数 `--ready` / `--complete`，旧名保留为别名。
  （「内置 Python 与依赖」原版发行包已经做到了，这次只是改名 + 换权重 + 给 `下载模型.bat` 加档位。）

**新增**
- 「试听一句话」：在「生成书 → ② 选声音」末尾输入一句，用当前音色 + 设置参数合成给你听；
  与正式生成同一条后处理链（净化 / 采样 / 段级电平 / 段间静音 / 语速 / 响度归一 / mp3），
  结果按指纹缓存在 `work/preview/`，同句重复点秒回；不写进书库。
- 书库试听：整本 + 每章，HTTP Range 可拖进度，弹窗 + 迷你播放条。
- 界面重构：四个页签（生成书 / 书库 / 多音字 / 设置）、三步卡片、底部任务栏；
  设置页 21 项分 5 组，每项标明「改了要重新生成 / 只重拼 / 只影响新内容」。
- 音色配置（预设）：音色来源 + 语速/精度/采样参数一起存，参考音频复制留存。
- 自查脚本 `tests/`：`check_api.py` / `check_pronounce.py` / `check_modules.py` / `check_frontend.js`。
- `setup.ps1` 自动准备 `ffmpeg` / `ffprobe`（约 200MB，取 FFmpeg-Builds 的 win64 版，只留两个 exe 到 `bin\`；
  `PATH` 里已有就跳过），仓库因此做到「一条命令即可从零构建」。
- `publish.ps1` 推送完顺带设置仓库 About（英文简介 + 10 个标签），没装 `gh` 就打印可粘贴的文案。

**修复**
- 多分册连做时状态栏停在「已完成」；改语速/静音/音质后「继续」不重新拼接。
- 推理精度、解码器精度、段级响度、目标电平未纳入段缓存指纹。
- 参考音频净化会插入纯静音、把短停顿拉长。
- 词首的「地」被词性兜底误判成助词；章级编码失败仍标「已完成」。
- 试听弹窗被长列表顶出屏幕；设置页首次进入空白；多音字删除按钮无响应。
- Windows 断连时刷屏的 `ConnectionResetError`。
- 仓库布局（`config.py` 与 `start_ui.ps1` 同级）下启动脚本找不到 `setup.ps1` 建的 `envs\audiobook`，
  退回系统 Python 后一 import 就挂；现在按目录名判断两种布局。
- `setup.ps1` 里 pip 失败不会中断（原生命令非 0 退出不抛异常），现在会停下并说明是 torch 还是 requirements。
- 打包脚本里「一键包/完整包」的分支判断写成了 `edition == 'lite'`，改名后永远走 else
  —— 一键包的《使用说明.md》会说「权重已随包附带」。改成先归一化 `lite` 布尔再分支。

**删除**
- `/api/voices`、`/api/ref-report`、`/api/rewrite/status`、`/api/polyphone/scan`、`/api/files`、`/api/file`、
  `/api/open-output` 与 `/files` 目录页（打开输出目录的 shell 兜底代码一并删掉，改用「复制路径」）。
- 设置项 `sim_min`；词表模块重复的导入解析器与模块级全局状态。
- `tests/check_frontend_api.py`（按便携版布局写死了 `audiobook_tool/`，在仓库布局下必崩；
  功能已由 `check_frontend.js` + `check_api.py` 覆盖）。

**开箱可用（一键包）**
- 启动时探测 `models\*\model.safetensors`：没有权重就在控制台直接提示「双击 下载模型.bat」，
  不再等到用户点「开始生成」才报错。
- `自检.bat` 的检查分成三类：**必需**（campplus / ffmpeg / ffprobe）、**需自行下载**（TTS 权重）、
  **可选**（示例参考音频）。缺权重不再算失败——自检会明确写「包本身完整」+「还差一步：下载权重」。
- 示例参考音频 `ref_tight.wav` 有版权，不随包分发；缺它不影响使用（上传自己的人声即可，
  `reference_audio\` 与 `work\` 在首次使用时自动创建）。

**模型（重要）**
- 仓库**不包含**任何权重：默认用 **1.7B-Base** 克隆、**1.7B-CustomVoice** 预置音色，原版默认是 **0.6B-Base**。
- `setup.ps1` 增加 `-Model 1.7b | 1.7b-cv | 0.6b | none`，并会下载 `campplus.onnx`（27MB）。
- 下载与摆放见 [docs/模型下载.md](docs/模型下载.md)。

**发布**
- `publish.ps1` + `一键发布.bat`：隐私自检（本机路径 / 密钥 / 私人素材名）→ 拦截 >5MB 与模型/音频/电子书文件 →
  用你的身份提交 → fork 上游 → 推送到你的仓库 → 设置仓库 About（简介 + 标签）。
- `docs/social-preview.png`：1280×640 分享卡片，在 Settings → Social preview 上传。
