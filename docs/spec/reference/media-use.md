# media-use · 已有材料的加工与理解

**目标契约。** [本机实现、可用格式与验证范围](../../../apps/media-use/README.md)只处理运营者显式授权的有限副本。目标是接收 File Store 原件、原渠道提供的片段或尚在可读期的端侧缓冲等受控材料引用。采集和实际输出由 [device-media](device-media.md) 执行。制作、读取和公开播放的许可各自核验。

## Action

| Action | 输入参数 | 用法与结果 |
| --- | --- | --- |
| `crop_image` | `image:ref, region:Rect, request_id:id` | 生成裁片，保留到原图的坐标映射。 |
| `sample_frames` | `video:ref, from_ms:int, to_ms:int, step_ms:int, request_id:id` | 按区间抽帧，保留实际帧时刻和缺帧范围。 |
| `make_image_grid` | `images:ref[], columns:int, request_id:id` | 拼图并返回格号、原帧引用与坐标映射。 |
| `render_media` | `tracks:object[], format:object, request_id:id` | 按轨道的输入区间、放置时刻及输出格式截取、转码或合成，返回新材料与时间映射。 |
| `read_ocr` | `image:ref, region?:Rect, languages?:str[], request_id:id` | 返回文字块、原图位置和无法辨认的区域。 |
| `transcribe_audio` | `audio:ref, language?:str, request_id:id` | 返回原轨道带时刻的转写、无法辨认的区间和覆盖范围。 |
| `identify_speaker` | `audio:ref, from_ms:int, to_ms:int, candidates?:ref[], request_id:id` | 按时段区分说话人和重叠发言。给定授权候选时可比对声纹，返回身份线索或未知。 |
| `detect_sound` | `audio:ref, question:str, request_id:id` | 定位指定声音，也可开放地问这段听到了什么。返回带时段和依据的测量、观察与推断。 |
| `locate_video` | `video:ref, question:str, from_ms?:int, to_ms?:int, request_id:id` | 定位可能相关的片段，区分实际检查与跳过的时段。 |
| `inspect_image` | `images:ref[], question:str, context_refs?:ref[], request_id:id` | 结合获准前文理解图片，返回观察、推断、图号及原始依据。 |
| `prepare_playback` | `media:ref, range?:object, request_id:id` | 为指定修订准备限时播放引用 playback_ref，确认可解码范围。此时保持静音。 |
| `get_operation` | `request_id:id` | 核对原加工任务、输出引用、覆盖范围、子调用与用量，不重复加工。 |

`Rect` 用源图像像素的 `x,y,width,height` 表示。时间以原轨道起点为零，毫秒区间左闭右开。`range` 表示 `{from_ms,to_ms}`。非法区域、空区间、非正步长、超量帧数或无法识别的坐标系要给出可修正原因。组合加工仍能从片段时刻、拼图格或裁片位置回到原件。只读到部分材料时明确标出缺口。[身份、成本和回执](../architecture/inference-and-media.md)

能直接用原轨回答时，调用方可把获准片段交给[本轮推理](../architecture/inference-and-media.md#media-window)，跳过本包。需要精确定位、测量、隔离音轨或适配处理端时才按需加工。若用 `locate_video` 找到候选时段，再用 `sample_frames` 或原声复核，各步分别给出实际检查范围。合成后的连续时间轴不能掩盖原轨断点或把不同视角合成一次亲历。

<a id="observation-review"></a>

## 回查观察程序的依据

例如技能图标变暗，先用 `sample_frames` 取操作前后与邻槽的画面，`crop_image` 裁出图标和提示区，按需用 `read_ocr` 读倒计时或失败提示。对齐同一时段的游戏声和独立的操作回执。将现场观察、程序判断和事后核实分开。用按键或变暗本身作成功标签会掩盖误判。材料不足就标出缺口。

这些成员只处理已取得的材料。连续取帧归 [device-media](device-media.md#capture)，端侧逐帧测量归[本地程序](computer-use.md#local-control)。回放时每一步只给当时可取得的前缀，后续画面留给评估。独立的施放记录另作复验，不能把同一段视频的相邻帧当成两次独立经历。回放不能证明未选路径的真实结果。

<a id="audio-evidence"></a>

## 从原声取得依据

处理端可在[持续感知](../architecture/inference-and-media.md#live-perception)时复用端侧测量，按轨道、代次和时间对齐，变化前后的背景也可作为依据。环境声检测与人声检测并行。区分确实检查过但没有检出、没有检查、材料缺失。结果允许为空，不要求逐句填满语气或情绪字段。

- **说话人。** `identify_speaker` 先按发言区间给出片段内的匿名标记，允许同一时段多人说话。优先使用独立音轨。混音可尝试分离，分不开时标出不确定的区间。短应答、插话或低质量片段可暂不署名，新证据可修正先前判断。单声道不能据此确定物理方位。
- **快速比对。** 在清晰的单人区间提取声纹，用仍有效、限用途、可撤销的候选引用在相同特征空间内就近比对。可在授权范围内短暂复用候选索引，撤权后立即停止使用。不给候选时只区分说话人。提供候选后仍须允许无人匹配，报告依据和歧义。声纹、语义和环境音特征分开使用，向普通对话模型只交付必要的候选线索。
- **测量与理解。** `detect_sound` 可用端侧算法给出人声间隔、基频走势、录音电平等，注明单位、方法和覆盖区间。模型可依据原声自由描述呼吸声、笑意或环境变化，另列“可能疲惫”等推测。录音电平受增益影响，句尾音高下降也不能单独确定情绪。与平时比较时，由调用者把测量结果连同获准的同一人、可比设备和场合的历史交给当前推理或[单次判断](model-use.md#audio-input)。

## 给调用者的约束

1. 先核对输入版本、可读范围和时效。`tracks` 每项带 `source`、可选 `range`、输出放置时刻 `at_ms` 与轨道种类。`format` 选提供方支持的容器、编码及必要参数。只截一段或转码传一轨即可。输出另存派生引用，不覆盖原件，不接收裸命令。合成作品受所有输入许可约束。
2. 裁切、抽帧、拼图和一般转码可在无模型时工作。优先使用能给出原始位置的本地解析器。语义问题可通过获准的 [model-use](model-use.md) 或端侧专用算法处理，记录实际方法与修订。未获准的远程处理直接拒绝。原始转写、推断和人的确认分别保留。
3. `identify_speaker` 不保存长期声纹、不建立身份绑定。是否留样、由谁核实和撤销交给样本维护方。未经授权的临时通话原声不能经派生文件、字幕或缓存变成长存材料。
4. 规则仅绑定所需的只读分析成员。`render_media`、`prepare_playback` 以及任何输出端控制单独授权。复用分析结果要复核材料、范围、方法修订和当下许可。
5. `prepare_playback` 固定作品修订、源摘要、允许区间、解码格式与时效。所得引用不含账户密钥，不授予公开播放权。目标端须能取得同一受控资源，离线、失权或找不到解码器要明确失败。真实播出见[独立音轨](device-media.md#playback)。小世界用场景服务自身的受控素材绑定，场景里听到的声音不会自动进入现实直播间。

**例子。** 从会议录像抽三帧拼图，OCR 发现“游标”一行，回到那一格的原帧和相邻音轨取证。字幕可以给出线索，结论要能回查具体版本和时间。若音轨已过期，回执明确只检查了哪些画面。原件及派生物的到期和撤读遵守来源限制。
