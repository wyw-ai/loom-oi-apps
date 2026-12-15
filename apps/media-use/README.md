# media-use 本地处理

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

## 装配

1. 将本目录的 `app.yaml`、`worker.py`、`store.py`、`signals.py`、`processors.py` 交给已安装依赖的 OIC。清单采用 OI 协议 1。OIC 的 `app_config` 中给 `media-use` 配置 `store`，取值为专用 SQLite 文件的绝对路径，父目录须存在且仅授权账号可访问。
2. 运行 `oic validate app.yaml`、`oic load app.yaml`。在 OIS 按需发布成员，例如服务名 `studio`，消费密钥来自环境变量 `LAB_CONSUMER`。不向匿名调用者开放。每个实例使用独立的库，禁止向同一受众开放库文件所在目录的通用文件工具。
3. 本机操作员为准确的服务、调用者与用途导入材料。以下示例使用 OIS 静态消费身份。若使用配对授权，须换成相应的受信身份。确认参数中的库路径与上一步相同。

```shell
python -B store.py --db /private/media.sqlite add sample.wav --service studio --identity consumer:studio:LAB_CONSUMER --ttl 300 --allow analyze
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

按来源分配 `analyze`（测量）、`derive`（制作副本）、`playback`（准备）、`voice`（独立单人轨的声纹用途）。图片或视频另可在 `analyze` 基础上授予 `vision`，允许[本地 model-use](../model-use/README.md) 解读单张 PNG。视频需先获准抽帧。派生结果继承所有输入授权的交集及最早到期时间，永不继承 voice。每次入库最长 24 小时，单份至多 16 MiB，库内原始与派生材料合计至多 512 MiB。回执的 `inputs`、`outputs` 和 `result` 可按时刻或坐标向上追溯。

| 成员 | 已支持 | 限制 |
| --- | --- | --- |
| crop_image、sample_frames、make_image_grid | 区域裁切、实际帧时刻、逐格源坐标 | JPEG、PNG、GIF、WebP，动态图需要帧时长，单次抽帧不超过 48 帧 |
| inspect_image、locate_video | 像素均值、相邻同尺寸帧的亮度变化和变化边界 | 只报告算法观测，无法回答任意语义问题。曝光变化和视角移动也会触发 |
| read_ocr | 本机 Tesseract TSV 文字块、置信度与源坐标 | 默认 eng，中文需安装 chi_sim 等对应语言包 |
| detect_sound | 10 ms 录音电平、活动间隔、稳定周期信号的过零估算 | 单声道 8–48 kHz PCM16 WAV，最长 60 秒。按 -42 dBFS 处理，仅低电平不能说明人在停顿，混合音和短声常无法估计周期 |
| render_media、prepare_playback | 同采样率 WAV 截取与叠加，静音准备最多一分钟的受控播放引用 | 合成格式取 `{"container":"wav","codec":"pcm_s16le"}`。尚无实际设备播放、视频转码或跨机媒体传输 |
| transcribe_audio、identify_speaker | 可选本地 Vosk 适配，缺少模型时明确拒绝 | 需另备 vosk 包、`asr_model` 模型目录、`language`，比对另需 `speaker_model` 与目的授权。限 16 kHz 单声道。输出对候选样本的相似度线索，不自动命名。未在真实语音上验收，未实现混音分离 |
| get_operation | 按受信访问身份与 Service 隔离成功回执 | 单机存储，不跨 Host 复用 |

权限、真实设备、推理、File Store 的完整目标见[调用契约](../../docs/spec/reference/media-use.md)。只有支持的格式和离线依赖就绪时才发布对应成员。
