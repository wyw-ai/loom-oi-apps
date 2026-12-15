# model-use · 一次推理

**实现范围。** [本机应用](../../../apps/model-use/README.md) 已有七个动作和文本推理适配，音视频和设备实测仍按下文目标验收。调用者可以是规则、Code Mode、普通 OIApp 或 Agent。只传本次问题与获准材料，不创建 Agent、Session、对话历史或新的任务循环。可单独安装，不要求 One、RA 或 Magpie 管理端在线。

## Action

| Action | 输入参数 | 用法与结果 |
| --- | --- | --- |
| `list_models` | `capability?:str, modality?:str` | 列出本次可用的模型或路由引用、输入组合、输出类型、读取方式、限制和允许的处理位置。 |
| `generate` | `inputs:object[], instruction:str, output_schema?:json, request_id:id` | 单次生成文本或经结构校验的结果。材料与指令分开提交。 |
| `evaluate_signal` | `question:str, evidence:ref[], choices?:str[], request_id:id` | 回答一个有范围的问题，返回判断、证据位置及不确定之处。即使给了选项也可证据不足。 |
| `extract_fields` | `sources:ref[], question:str, output_schema:json, request_id:id` | 从指定材料按结构提取，区分缺项与空值，返回字段出处及未满足的约束。 |
| `embed` | `inputs:object[], request_id:id` | 返回逐项向量或受控引用、对应输入位置、模型修订、维度、归一化及向量空间标识。 |
| `rerank` | `query:object, candidates:object[], request_id:id` | 只对给定候选排序，返回原候选标识、次序、可用分值与未处理项。 |
| `get_operation` | `request_id:id` | 按原请求查状态、获准结果、实际模型和逐次用量，不重新推理。 |

参数后带 `?` 表示可省。`ref`、`request_id`、异步结果和计费沿用[共同约定](../architecture/inference-and-media.md)。五项实际推理可选传 `model_ref`，只能从同一 Service 的可用目录收紧选择。通常绑定一个用途固定的成员即可省去选模。提供方在回执中区分请求的路线和实际执行模型。无权查看账户者只能看到获准的用量与核对引用。

## 如何选

- 有固定字段或匹配条件时直接计算。要从候选中判断，选 `evaluate_signal`。需要逐个字段和出处，选 `extract_fields`。仅在前两者无法表达任务时给调用者开放 `generate`。
- `inputs`、`query` 与候选项以 `{text}` 或 `{ref}` 表达内容，每项只取一种。候选额外带调用方给定的唯一 `id`。文本继承来源和用途限制。模型看不到凭据、未授权历史、任意网址抓取器或执行工具。图像、声音等只在目录确认支持该模态且允许相应处理位置时使用。
- `evaluate_signal` 的 `result` 包含 `answer`、`evidence` 和 `uncertainty`。给出选项时答案限于选项，证据不足时 `answer=null` 并说明还缺什么。出处只能指向实际输入中的位置。模型意见不能替代已送达、已授权等真实回执。结构化输出先核对 schema，无法满足必填或原文依据时保留缺口，不补造字段。
- 向量索引由使用方维护。空间标识包括编码模型、修订和预处理方式。换空间后分开检索或重建，维度相同也不能直接混排。重排只处理给定候选，不反查其他材料，不把高分当作身份确认。

<a id="native-input"></a>

## 直接看画面、听音轨

1. **先看实际能力。** `list_models` 按成员和路线给出验证过的组合。分别列出文字、图像、音频、视频及能否同次联合输入，标明是否支持整段、抽帧、按需读取，以及时长、分辨率、数量和处理位置等限制。支持视频可能只支持无声画面。支持分别读音频和图像也未必能同步理解两者。调用前按本次材料和 Service 的用途约束再核对，不能从模型名称推断。
2. **只给这次的问题和材料。** `evaluate_signal.evidence`、`extract_fields.sources`、`generate.inputs` 沿用已有引用，可直接包含[有界的原音视频](../architecture/inference-and-media.md#media-window)。可一次交付，或由适配器先给有限的轨道与时长信息，按模型请求在范围内补取指定时段、画面区域、采样密度或音轨。每次补取都由受信执行端核验并记录。只有本次输入的临时标识能解析，模型不能自行打开设备、调用任意 Action、读取其他轨道或取得永久地址。
3. **限制一次请求内的读取。** 执行端约束累计读取量、次数、时限和费用。所有补读关联原 `request_id`。若需多次请求上游，每一次都按[实际尝试](../architecture/inference-and-media.md)核算。到限、撤权或过期后停止相应补读，不再向失权方交付材料。原生输入必需而路线不满足时如实返回缺口。只有用途允许替代时才可采用抽帧、文字等已授权材料，在结果中注明替代范围。
4. **核对产出。** 目录分别声明每项能交付的文本、结构化结果、向量或排序。若 `generate` 路线支持生成媒体且获准，可在约定结构中返回有期限的产物引用，标明生成来源。能听不代表能出声，能生成声音不授予播放权限。描述、预测及动作建议均为结果，实际执行另行核权取证。

这类单次推理不持有跨请求的连续控制状态。模型内部特征不进入通用材料协议。确需共享检索特征时走 `embed` 的受控结果及空间校验。

<a id="audio-input"></a>

## 一次听取原声

`list_models` 按实际路线区分原声音频理解和仅能读转写。调用者可用 `evaluate_signal` 提开放问题，将获准的音频片段引用、测量和可比历史放进 `evidence`，省略 `choices`。允许模型报告未预列的现象，分开描述听感和判断。没有个人基准时只能说明这次的表现。回执标明实际输入模态、处理过的片段和缺口，核实时能区分模型听取原声、只读转写和只读声学测量。要求原声而路线不支持时明确返回缺口，不能静默改用字幕作答。

若已授权的专用声纹编码器通过 `embed` 发布，输出限用途的特征引用，供受信的特征索引或匹配端解析。声纹提取、长期留存和绑定人物分别核权。持续通话可由[当前会话](../architecture/inference-and-media.md#live-perception)直接处理音频，无需本服务代管实时连接。

## 给规则授权

`fast-judge` 可只发布 `evaluate_signal` 和受限的 `get_operation`。在 [Code Mode](https://github.com/wyw-ai/loom-oi/blob/main/docs/spec/reference/code-mode.md) 的程序修订中绑定本地名、Service 成员、来源、问题模板与输出范围。按[规则执行权限](https://github.com/wyw-ai/loom-oi/blob/main/docs/spec/reference/rule-engine.md)限制证据、调用次数与费用。下面是依赖调用示意，标识由宿主为本次判断分配。

```lua
local r = tools.call("fast-judge.evaluate_signal", {
    question = "答复是否明确了第七版接口的游标字段？",
    evidence = {input.question_ref, input.reply_ref},
    choices = {"明确", "部分", "无关"},
    request_id = input.judgement_request
})
```

拿到 `succeeded` 后核对出处。只说“收到”可归为部分回应，判断不明确时保留待核。程序返回候选意图，实际投递由规则引擎在提交前重查。不能通过模型输出增加依赖、改规则、触发工具或修改预算。重放和超时见[验收](../goals/inference-and-media.md)。

## 部署

服务可绑定限定用途的 Magpie lane 或兼容的本地模型，也可接专门的判别或向量执行器。由部署方声明协议、输入上限、受支持操作、实际可用的备选与数据去向。未支持的能力不发布。仅允许本地处理时，模型不可用就返回缺口。凭据仅在执行端保管。

[magpie-use](https://github.com/wyw-ai/loom-magpie-use) 维护账户、路由、额度与管理授权。调用模型只需要消费权限。RA 的持续推理仍直连已配置的模型服务。One 可以安排预算、选择 Service 和事后复核。本包不提供供应商管理或 Agent 配置入口。
