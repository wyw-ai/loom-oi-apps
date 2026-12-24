# media-use 本地处理

从 OIS 的 `GET /api/v1/consumer/instances` 核对目标通道和应用，将示例的 `inst-example` 换成该实例的 `id`。素材和回执按受信的 `context.instance_ref` 与 `context.access_identity` 隔离。不同实例使用同一素材时，持有方须分别授权。

对已授权的有限材料进行测量、裁切和复核。程序不会主动打开屏幕、麦克风、URL 或用户指定的任意文件，也不会调用在线推理。授权入口仅由本机操作员运行。Agent 只能提交受控引用，不能自行录音、读取路径、延长权限或批准公开播放。

## 最短联验

在本目录使用 Python 3.11 或更新版本，执行以下命令。测试仅生成临时 PCM WAV、动画 GIF 和文字图片。

```shell
python -m pip install -r requirements.txt
python -B test_media.py
python -B test_oi.py
```

第一组测试核对 440 Hz、820 ms 低电平、330 Hz、约 6 dB 降幅、30 ms 短声及 40 ms 闪光，验证抽帧、局部变化、拼图、音轨合成和带依赖的撤权。安装本地 Tesseract 与英文语言包后会测试真实 OCR。第二组需要相邻的 loom-oi 仓库和 Go，构建临时 OIS/OIC 并只在本机联验。

若同时检出了 3d-scene-use，运行 `python -B test_oi.py --music-room`。测试进程给本机 OIC 加载两个包，进入样例房间、走近摆锤、推一下。只给本机分析器授权本轮生成的一帧及两段 WAV。从波形测得 660、330 Hz 才通过，不能用碰撞事件自带的音高当测量结果。

起音周期回归可用 `python -B -m unittest test_media.TestMedia.test_attack_keeps_higher_frequencies`。它在 8、16、44.1、48 kHz 下各测五种带低电平前导和衰减的音。WebM 录屏中的 Opus 起音曾让过零间隔不稳定，旧版自相关只搜索到 450 Hz，将 660 Hz 的两个周期误当成一个周期。现在两条路径都按 65–2000 Hz 查验，并比较插值后的相关峰。混合声、噪声和接近频带边界的信号仍可能无法判断。

要用浏览器重新录制、解码、授权分析再撤权，可在相邻的 3d-scene-use 仓库按 `docs/mapping.md` 运行 `python -B tests/recording_e2e.py --report dist/recording-check.json`。验收记录在该仓库的 `docs/validation/recordings-20261216.json`。

## 装配

1. 将本目录的 `app.yaml`、`worker.py`、`store.py`、`signals.py`、`processors.py`、`speakers.py` 交给已安装依赖的 OIC。清单采用 OI 协议 1。OIC 的 `app_config` 中给 `media-use` 配置 `store`，取值为专用 SQLite 文件的绝对路径，父目录须存在且仅授权账号可访问。
2. 运行 `oic validate app.yaml`、`oic load app.yaml`。在 OIS 的 `instance_grants` 中按通道和应用授予所需动作，消费密钥来自环境变量 `LAB_CONSUMER`。不向匿名调用者开放。每个实例使用独立的库，禁止向同一受众开放库文件所在目录的通用文件工具。
3. 本机操作员为准确的实例、调用者与用途导入材料。以下示例使用 OIS 静态消费身份。若使用配对授权，须换成相应的受信身份。确认参数中的库路径与上一步相同。

```shell
python -B store.py --db /private/media.sqlite add sample.wav --instance-ref inst-example --identity consumer:inst-example:LAB_CONSUMER --ttl 300 --allow analyze
```

命令会返回由程序分配、固定修订的 `clip_…` 引用。示例调用 `detect_sound` 的参数如下。

```json
{"audio":"clip_…","question":"什么时候有明显电平变化？","request_id":"sound-1"}
```

若原轨丢失了 300 到 500 毫秒之间的样本，入库时附加 `--gap 300 500`。可以重复传入已排序的毫秒半开区间。原轨时间轴须保留空缺位置。检测只报告实际可检查的 `checked`、未检查的 `gaps` 以及区间内的信号。视频若覆盖缺口，整帧跳过，也不跨断点计算变化。低电平与断流因此可以区分。语音识别、音轨合成和准备播放会拒绝不连续来源。

合成测试使用一秒持续的 220 Hz 背景音，叠加约 107、206、305 毫秒三个瞬态脉冲。正常时给出三个 10 毫秒定位窗口；从 300 毫秒断流时只给前两个并标明缺失段。测试核实局部变化与测量覆盖，不据此判断实际声源是敲键盘、领夹麦接触或其他声音。

复核用 `get_operation`，参数为 `{"request_id":"sound-1"}`。同一调用范围与请求号重复提交相同参数会返回原成功回执，参数冲突会被拒绝。失败、未知或超时不能当作没有观察到变化。

```shell
python -B store.py --db /private/media.sqlite revoke clip_…
python -B store.py --db /private/media.sqlite prune
```

撤销或过期会清除本库内该副本、全部下游派生物和受影响的回执正文，保留去重所需的请求标识与摘要。不要将敏感原文用作请求号。处理完成前再次复核授权。运行中的 worker 每三秒清理一次，并在新调用前核查。服务停机期间可以单独执行 prune。SQLite 使用 secure_delete，数据库本身没有加密，应放在受保护的本机卷，作为临时数据排除在通用备份之外。已离开本库的结果、输入原文件及其他系统的日志不受此清理控制。

## 能力与边界

按来源分配 `analyze`（分析）、`derive`（制作副本）、`playback`（准备）。在分析许可之外，`voice` 允许专用声纹比对，`audio` 允许本机原声推理，`vision` 允许[本地 model-use](../model-use/README.md) 解读单张 PNG。视频需先获准抽帧。派生结果继承所有输入授权的交集及最早到期时间，永不继承 voice、audio。每次入库最长 24 小时，单份至多 16 MiB，库内原始与派生材料合计至多 512 MiB。回执的 `inputs`、`outputs` 和 `result` 可按时刻或坐标向上追溯。

| 成员 | 已支持 | 限制 |
| --- | --- | --- |
| crop_image、sample_frames、make_image_grid | 区域裁切、实际帧时刻、逐格源坐标 | JPEG、PNG、GIF、WebP，动态图需要帧时长，单次抽帧不超过 48 帧 |
| inspect_image、locate_video | 像素均值、相邻同尺寸帧的亮度变化和变化边界 | 只报告算法观测，无法回答任意语义问题。曝光变化和视角移动也会触发 |
| read_ocr | 本机 Tesseract TSV 文字块、置信度与源坐标 | 默认 eng，中文需安装 chi_sim 等对应语言包 |
| detect_sound | 10 ms 录音电平、活动间隔、瞬态、周期变化及连续背景 | 单声道 8–48 kHz PCM16 WAV，最长 60 秒。按 -42 dBFS 处理，过零估算配合归一化自相关。低电平不能说明人在停顿，混合音和短声常无法估计周期 |
| render_media、prepare_playback | 同采样率 WAV 截取与叠加，静音准备最多一分钟的受控播放引用 | 合成格式取 `{"container":"wav","codec":"pcm_s16le"}`。尚无实际设备播放、视频转码或跨机媒体传输 |
| transcribe_audio | Windows SAPI 或本机 Vosk | SAPI 仅提供整段中文听写。Vosk 需另备 vosk 包、`asr_model` 模型目录和 `language` |
| identify_speaker | 本机 CAM++ 与 pyannote，或 Vosk 单人声纹适配 | 16 kHz 单声道。CAM++ 支持匿名分段和重叠提示。Vosk 需额外配置 `speaker_model` 目录，限已知独立单人轨，无分段。两者均不绑定身份 |
| get_operation | 按受信访问身份与实例隔离成功回执 | 单机存储，不跨 Host 复用 |

权限、真实设备、推理、File Store 的完整目标见[调用契约](../../docs/spec/reference/media-use.md)。只有支持的格式和离线依赖就绪时才发布对应成员。

## 离线分段与候选比对

在 Windows x64 上，操作员用已装基础依赖的 CPython 3.14 虚拟环境运行下面两条命令。安装脚本在本地校验 PyPI wheel、模型文件及压缩包的固定 SHA-256，拒绝替换其他版本的包。已装同版本包直接复用。OIC 运行时不联网下载模型。

```powershell
python -B install_speech.py --models F:\private-models\speech
python -B test_speech_windows.py --models F:\private-models\speech
```

安装器会输出可合入 `app_config.media-use` 的配置。依赖为 [Sherpa-ONNX](https://github.com/k2-fsa/sherpa-onnx) 2.0.4 与 NumPy 2.5.5。模型来自 [Sherpa 说话人模型发布页](https://github.com/k2-fsa/sherpa-onnx/releases/tag/speaker-recongition-models) 的 [CAM++ 中文模型](https://www.modelscope.cn/models/damo/speech_campplus_sv_zh-cn_16k-common)（Apache-2.0）及[分段模型发布页](https://github.com/k2-fsa/sherpa-onnx/releases/tag/speaker-segmentation-models)的 [pyannote segmentation 3.0](https://huggingface.co/pyannote/segmentation-3.0)（MIT，© 2022 CNRS）。模型与动态库不入 Git。其他平台需自行提供兼容的 CPU 运行时及相同摘要的模型。

```yaml
speaker_backend: campplus
speaker_model: F:/private-models/speech/campplus.onnx
segmentation_model: F:/private-models/speech/segmentation.onnx
```

原声和候选均须通过 `--allow analyze voice` 登记为获准的 16 kHz 单声道 PCM16 WAV。调用 `identify_speaker` 时传入实际引用。省略 `candidates` 则仅对本段匿名分组。此处的编号只在本次判断内有意义。

```json
{"request_id":"turns-1","audio":"clip_…","from_ms":0,"to_ms":4200,"candidates":["clip_…"]}
```

- 只有独立且连续至少 1000 毫秒的段才尝试匹配。候选最多五个，每个不超过 15 秒。检测出多位说话人或缺少足够清晰语音的候选列入 `excluded_candidates`。重叠发言的部分不参与比对，不进行波形分离。检测可能漏掉重叠、把一人拆成多人或把多人合并。
- `result.segments` 使用原音轨上的 `from_ms` 和 `to_ms` 标记边界，`speakers` 为匿名数组。`status` 可为 `anonymous`、`overlap`、`too_short`、`low_quality`、`unknown`、`ambiguous` 或 `clue`。余弦相似度至少 0.60 且领先次高项至少 0.10 才给出候选引用。这是保守的起步阈值，未按个人设备校准。相似度不是身份概率。禁止用作权限、活体或本人认证。
- 192 维向量只在内存中使用。短期索引仅缓存候选，以 Worker、方法、访问范围、授权、引用及摘要隔离，最多 32 项、最长 60 秒，受原件期限约束。每次处理重新核权，撤销后不可继续使用。每三秒和每个后续请求前清理失效索引。请求重放、处理中和回执交付均校验来源。只要某个候选撤销，依赖其结果的回执也不可读。
- `timing_ms.first_eligible_audio` 是从查询区间起点累计到第一段可比人声的音轨时间，不能当成端到端延迟。其余字段测量 CPU 加载、分段、候选准备、提取和检索。测试脚本另计整个进程内调用的时间，使用三种本机合成音色、不同短句、重叠发言和库外音色。结果不能代表真人识别准确率。

可选的 Windows 中文离线听写在配置里加入 `asr_backend: sapi` 和 `sapi_script`，后者指向由操作员控制的 `loom-one/scripts/speech.ps1` 本机绝对路径。测试脚本追加 `--sapi-script` 及路径可做内存听写回环。`transcribe_audio` 只需 `analyze`，每次 0.25 至 15 秒，`language` 可省略或传 `zh-CN`。听写只涵盖单段输入，时间戳指整段，不能用于确定逐字时刻。

`detect_sound` 的 `changes` 记录周期估计变化，以及连续可读区间里至少三次瞬态后、至少 300 毫秒未再检测到瞬态的范围。断流会中止统计。持续电平、脉冲和周期是测量，不能自动认定为键盘、音乐、叹气或情绪。语义判断可以把另获 `audio` 授权的原件和可比文字材料交给 model-use 复核。
