# model-use

从 OIS 的 `GET /api/v1/consumer/instances` 核对目标通道和应用，将示例的 `inst-example` 换成该实例的 `id`。素材和回执按受信的 `context.instance_ref` 与 `context.access_identity` 隔离。不同实例使用同一素材时，持有方须分别授权。

给规则、程序和 Agent 做一次有依据的推理。OIC 加载 [app.yaml](app.yaml)，运行 Python 3.11 以上，先安装 [requirements.txt](requirements.txt)。进程从启动配置读取路由和授权。下面的本地示例需按实际实例更换实例引用、身份、地址、模型名和密钥文件。

```yaml
db: /srv/models/receipts.sqlite
routes:
  local:
    model: one-local
    location: local
    revision: model-v1
    base_url: http://127.0.0.1:8080/v1
    key_file: /srv/models/key
    structured_output: json_schema
    max_chars: 12000
    timeout: 45
    actions: [generate, evaluate_signal, extract_fields]
grants:
  - instance_ref: inst-example
    identity: consumer:inst-example:READER
    routes: [local]
    default: local
    actions: [list_models, generate, evaluate_signal, extract_fields, get_operation]
    materials: {}
```

通过 `list_models` 查获准路线和实际动作。输入 `{"request_id":"summary-001","instruction":"用一句话概括","inputs":[{"text":"试音完成，两处有杂音。"}]}` 调用 `generate`。判定与抽取需要授权材料引用，由宿主在 materials 中配置每项的 `text`、秒级 UNIX 到期时间 `expires` 和 `actions`。来源和问题分开传入。只有上游实际提供 embeddings 或 rerank 接口时才配置相应动作。

SQLite 保存请求摘要、来源引用、模型与修订、已知用量和结果。重试同一身份与实例的 `request_id` 前核对参数，按原权限查 `get_operation`。中断后结果可能是 `unconfirmed`，需要先核对上游。输出未通过校验时为 `invalid_output`。调用不会改写材料或自动建立长期记忆，也不会自动授权后续行动。运行 `python -B test_worker.py` 验证七项动作、图像授权、撤销、去重与过期处理。测试用本地模拟推理端检查协议，不需要显卡。

## 本机图片判断

部署者确认模型能读图片后，在上例的 `routes.local` 下加 `vision: true`，在同一调用人的 grant 下加 `media_store: /srv/media/material.sqlite`。素材库必须已经存在，路径必须是本机绝对路径。保留同级 [media-use](../media-use/) 的 `store.py` 和 `signals.py`，独立打包时可将这两个文件一同放进 worker 目录。推理端必须配置 `location: local` 和严格格式 `http://127.0.0.1:端口/v1`。图片请求禁用代理和重定向。部署者须确保该服务只做本机推理并关闭内容日志。

默认按当前 `model-use` 实例和调用身份查找媒体。若同一用户的素材已登记在独立的 `media-use` 实例下，操作员可在上述模型授权项中配置以下字段。

```yaml
media_store: /srv/media/material.sqlite
media_caller:
  instance_ref: inst-media
  identity: consumer:inst-media:READER
```

`media_caller` 仅允许从启动配置的 `grants[]` 读取。操作员应核对两个实例属于同一用户，两端身份均须为 `consumer:<各自的实例 ID>:<同一凭据环境变量名>`。示例中两端使用 `READER`。只使用指定媒体身份查库，配置错误或素材不匹配时拒绝请求。模型调用参数不能指定该身份。图片和音频沿用原有用途、到期时间和完整性检查。回执仍归原模型调用人所有，撤销映射后不可继续读取关联结果。

以下示例按默认方式为当前模型实例登记图片，授权 15 分钟。若配置了 `media_caller`，登记时使用其中的实例 ID 和身份。

```sh
python -B ../media-use/store.py --db /srv/media/material.sqlite add /srv/import/frame.png --instance-ref inst-example --identity consumer:inst-example:READER --ttl 900 --allow analyze vision
```

Agent 先调用 `list_models`，传 `{"capability":"evaluate_signal","modality":"image"}`。在下例里把 `clip_...` 换成登记时得到的引用，再调用 `evaluate_signal`。

```json
{"request_id":"lamp-001","model_ref":"local","evidence":["clip_..."],"question":"指示灯是什么颜色？","choices":["红","蓝","绿"]}
```

一次只接受一张静态 PNG，最多 4,194,304 像素，原件和重编码产物各不超过 8 MiB。不接收图片路径、网址、原始编码或混合材料。服务读取获准的原件，校验身份、用途、期限与摘要，移除附加元数据后以 OpenAI 兼容的图片消息发送。结果中的 `evidence:[0]` 指向这张图片。证据不足时允许 `answer:null` 和空证据数组。

返回前、重复请求和查询 `get_operation` 时均重查权限、摘要与期限。撤销或过期后拒绝读取，重试不会再次调用模型。本地推理回执不保存图片。已送达的结果和原持有方的素材需要分别管理。

## 本机原声判断

操作员确认上游能处理 OpenAI 消息格式的 `input_audio` 后，在 `routes.local` 中加 `audio: true`，并在该身份的授权配置中设置 `media_store` 为 [media-use](../media-use/README.md) 的绝对库路径。只允许显式声明的本机 `http://127.0.0.1:端口/v1`，不跟随重定向、不读取代理。模型支持图片不代表也支持原声。每一份原件都要求 `analyze` 和 `audio`，仅有声纹授权 `voice` 不会把录音交给通用推理端。

先用 `list_models` 查询 `{"capability":"evaluate_signal","modality":"audio"}`。当前可读取一段完整的 16 kHz 单声道 PCM16 WAV，时长 0.25 至 15 秒。允许同时提供同一授权下的文字测量和个体基准。以下示例将音频放在索引 0，操作员登记的测量文字放在索引 1。没有可比历史时只能说明本次观察。

```json
{"request_id":"hear-1","question":"分别说出能听到的变化、测量依据和仍不能确定的解释。","evidence":["clip_…","measurements-1"]}
```

也可用 `extract_fields.sources` 携带相同引用并提供 `output_schema`。仅检验结构和引用索引，不担保推断准确。回执的 `inputs` 标明模态、序号及音轨覆盖范围。传输未确认时只能证明本机尝试提交这些输入，不能证明模型已听到。缺口、超限、未开放原声路线、用途不符或过期均拒绝，不会默换字幕。输入不接受 URL、路径、裸编码或与图片同传。

发送前按原授权与摘要复核，将 PCM 重新封装为 WAV 并移除附加元数据。回执不保存音频、编码数据或声纹。结果、重复请求和回执查询均受原件授权约束。推理端应由操作员管理日志和材料保留策略。单元测试使用本机 HTTP 夹具检查负载格式、结构化依据、越权、撤销和重试，未验证实际音频模型的语义效果。

## 来源核验

有证据要求的判断与字段提取默认要求供应端返回 JSON 对象。支持 JSON Schema 的推理端可按上面的配置启用 `structured_output: json_schema`，将候选值和材料序号传入解码约束。提取时允许缺项，不强迫模型填入没有依据的内容。响应仍需经过本地校验，越界序号、重复引用及无对应字段的引用标为 `invalid_output`。已有请求的回执不会触发二次推理。模型指出的序号只表示它选择了这份材料，事实是否成立仍由调用者核对。
