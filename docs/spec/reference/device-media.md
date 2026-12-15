# device-media · 现场采集和播放

**目标契约，待实现和真机验证。** 先由 `computer-use` 的设备侧实现按能力发布独立媒体 Service，共用窗口、桌面、设备、音频和接管驱动。`device-media` 是来源标记，实际调用取已发布成员。这里不要求另建仓库或第二套驱动。权限分别授予采集、回读、选留和输出。

## Action

| Action | 输入参数 | 用法与结果 |
| --- | --- | --- |
| `list_sources` | `kind?:window/screen/app_audio/system_audio/microphone, window_id?:id` | 列出获准的画面及音轨来源、范围和实际可用性。 |
| `list_outputs` | `occasion_id:id` | 列出本场合可用的输出及隔离能力。 |
| `capture_frame` | `source_id:id, region?:Rect` | 返回一帧及采集时刻、坐标系和材料引用。 |
| `start_capture` | `source_ids:id[], occasion_id:id, request_id:id, region?:Rect` | 开始受限采集，返回 capture_id、时钟和实际轨道。 |
| `stop_capture` | `capture_id:id` | 停止指定采集，确认最终覆盖及可读取状态。 |
| `read_clip` | `capture_id:id, from_ms:int, to_ms:int` | 按采集时间轴读取有限片段，报告缓冲过期和缺口。 |
| `retain_clip` | `capture_id:id, from_ms?:int, to_ms?:int, request_id:id` | 仅将获准选留部分交给原件存储，返回 file_ref。临时通话原声不得选留。 |
| `bind_output` | `occasion_id:id, output_id:id, media_session_id?:id, playback_ref?:ref, request_id:id` | 二选一绑定实时会话或有限作品，返回 binding_id。作品另返回暂停的独立 source_id。 |
| `start_playback` | `binding_id:id, request_id:id` | 复核作品、受众及实际输出后启动该作品播放，返回本次播放标识和开始状态。 |
| `stop_playback` | `binding_id:id, request_id:id` | 停止作品播放并释放对应绑定，返回最后能证实的位置。 |
| `get_playback_state` | `binding_id:id, utterance_id?:id` | 查绑定、播放位置、结束或中断原因及可证范围。持续语音和即时打断走媒体连接。 |

`occasion_id` 指已核实的场合，限制到实际账号、会话、设备、轨道与受众。由受信绑定解析。窗口重建、使用者接管或切换输出时暂停受影响操作，重新核实来源。没有指定窗口或音轨时不自动扩大到全屏或整个系统音。重复的设备操作按[受理记录](../architecture/inference-and-media.md)返回原绑定和实际状态。

<a id="capture"></a>

## 采集与临时缓冲

采集回执给出采集起点、可读区间、各轨时钟及缺口。`read_clip` 以采集起点为零，使用毫秒半开区间。片段保留到各原轨道时刻的映射。断流、丢帧、静音和重新接入须标明实际已知的范围，换源后区分轨道代次。采集不连续的部分不能作无人讲话或环境安静的依据。

**向获准程序交付现场。** [执行位置](../architecture/inference-and-media.md#placement)确定后，将读取权限限定到接收实例、执行、`capture_id`、来源和轨道代次、区域、用途与期限。同一 OIC 内可协商使用本机只读缓冲引用，由受信宿主解析。跨机只传获准外发的轨道、区域或特征，不能转交本机句柄。缓冲被覆盖、换源、撤权或执行结束时，停止相应交付，旧引用失效。连续采集无需逐帧调用 `capture_frame`，限时取样也不授予 `retain_clip` 权限。

**同一视野怎样关联到操作。** 在设备能够核实窗口和输入资源对应关系时，`list_sources` 可返回关联的 `surface_id`。实时帧或 `capture_frame` 结果可带同一代次的 `frame_ref`、采集时刻与 `layout_rev`，供 [computer-use](computer-use.md#input-step) 复核。无法确认绑定时仍可按权限观察，操作前另取目标窗口的新画面。若需核实输入后的变化，按设备回执与帧采集时钟对齐，时钟误差覆盖动作前后时只能报告先后未定。采集、停采和播放控制均不改变键鼠控制权。

`read_clip` 可交回[有界的片段引用](../architecture/inference-and-media.md#media-window)，由采集端固定来源、代次、实际可读区间、各轨和区域的限制及期限。转交时只选本次获准的子集。游戏窗口、游戏端音频与对端语音各有自己的采集依据，不从对端的描述推断能读到对端桌面或耳机。临时引用不延长滚动缓冲，到期区间、重连前的旧轨道不能用当前同名来源填补。

能分轨时保留获准的对端、本机麦克风与自身播放来源。只有混音时标明混音。设备可用己方播放作回声消除参考，标明实际降噪等处理。允许收听背景时，即使无人说话也在短时缓冲中保留获准的连续声音，避免人声检测截掉环境变化。实时采集不自动授予向模型转交原声的权限。

缓冲长度以设备回执为准。临时通话原声仅在可读窗口内用于获准处理。`retain_clip` 省略边界时最多覆盖当前可留范围，撤权、停采和过期会关闭相应读取。连续输出与打断在授权媒体连接内处理，通话控制与能否双向出声分别验证。

### 端侧如何保住短暂线索

采样、轻量变化检测、完整识别和模型判断可以各按所需时限运行。按来源和轨道代次分开缓冲，慢请求不能阻塞采样。普通位置更新可合并，只取最新有效帧。转瞬即逝的闪光或提示音要能定位到变化时段，在授权期限内保留供核对的前后片段。停手、撤权、接管和输入回执单独处理，不能被合帧或清理媒体积压丢弃。

按[注意力与任务](../architecture/inference-and-media.md#combine)调整局部采样和复查开销。对照短提示出现时间与轨道覆盖，分别记录未采到、采到但未识别、识别后已来不及行动。设备能力或预算不足时报告实际缺口，不能把缺口当作平静或安全。[短提示验收](../goals/inference-and-media.md#wow)

<a id="playback"></a>

## 把成品 A 播到指定直播间

1. 获准的使用者沿作品交付回执确认成品 A 的原件与摘要。调用 [prepare_playback](media-use.md)，取得有限 `playback_ref`。准备完成时没有公开音轨。
2. `list_outputs` 选定目标直播的独立节目输出。`bind_output` 只绑定该作品，核实播放权、范围、实际受众与目标端的解码能力。取得 `binding_id` 和尚未出声的 `source_id`。若无法隔离，停止并告知缺口。
3. 直播适配器读取当前节目源，通过 `live.set_program_sources` 提交保留所需画面并包含该独立音轨的完整集合，复查 `live.get_live_state`。目标场合或节目源被换掉时不启动。`start_playback` 再核对绑定与授权，重复请求不能从头重播。
4. `get_playback_state` 报告准备、播放中、结束、停止或中断，以及可证实的媒体位置。设备已发出、平台已接收、观众端实际听见是三种证据。只确认其中一种时明确说明。断线后按原绑定查询。
5. 结束、`stop_playback`、接管或撤权立即使该音轨静音并回收绑定。平台端移除对应源时保留其他节目源。旧绑定不能重新启动，已停止的位置仍可按权限核对。实时会话用 `media_session_id` 和实时连接控制，不能借有限作品的启停操作接管一通电话。
