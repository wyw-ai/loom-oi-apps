# model-use

给规则、程序和 Agent 做一次有依据的推理。OIC 加载 [app.yaml](app.yaml)，运行 Python 3.11 以上，先安装 [requirements.txt](requirements.txt)。进程从启动配置读取路由和授权。下面的本地示例需按实际 Service 更换身份、地址、模型名和密钥文件。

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
  - service: perception
    identity: consumer:perception:READER
    routes: [local]
    default: local
    actions: [list_models, generate, evaluate_signal, extract_fields, get_operation]
    materials: {}
```

通过 `list_models` 查获准路线和实际动作。输入 `{"request_id":"summary-001","instruction":"用一句话概括","inputs":[{"text":"试音完成，两处有杂音。"}]}` 调用 `generate`。判定与抽取需要授权材料引用，由宿主在 materials 中配置每项的 `text`、秒级 UNIX 到期时间 `expires` 和 `actions`。来源和问题分开传入。只有上游实际提供 embeddings 或 rerank 接口时才配置相应动作。

SQLite 保存请求摘要、来源引用、模型与修订、已知用量和结果。重试同一身份与 Service 的 `request_id` 前核对参数，按原权限查 `get_operation`。中断后结果可能是 `unconfirmed`，需要先核对上游。输出未通过校验时为 `invalid_output`。调用不会改写材料或自动建立长期记忆，也不会自动授权后续行动。运行 `python -B test_worker.py` 验证七项动作、图像授权、撤销、去重与过期处理。测试用本地模拟推理端检查协议，不需要显卡。

## 本机图片判断

部署者确认模型能读图片后，在上例的 `routes.local` 下加 `vision: true`，在同一调用人的 grant 下加 `media_store: /srv/media/material.sqlite`。素材库必须已经存在，路径必须是本机绝对路径。保留同级 [media-use](../media-use/) 的 `store.py` 和 `signals.py`，独立打包时可将这两个文件一同放进 worker 目录。推理端必须配置 `location: local` 和严格格式 `http://127.0.0.1:端口/v1`。图片请求禁用代理和重定向。部署者须确保该服务只做本机推理并关闭内容日志。

先由持有方为这次 Service 和身份登记图片，示例中授权 15 分钟。

```sh
python -B ../media-use/store.py --db /srv/media/material.sqlite add /srv/import/frame.png --service perception --identity consumer:perception:READER --ttl 900 --allow analyze vision
```

Agent 先调用 `list_models`，传 `{"capability":"evaluate_signal","modality":"image"}`。在下例里把 `clip_...` 换成登记时得到的引用，再调用 `evaluate_signal`。

```json
{"request_id":"lamp-001","model_ref":"local","evidence":["clip_..."],"question":"指示灯是什么颜色？","choices":["红","蓝","绿"]}
```

一次只接受一张静态 PNG，最多 4,194,304 像素，原件和重编码产物各不超过 8 MiB。不接收图片路径、网址、原始编码或混合材料。服务读取获准的原件，校验身份、用途、期限与摘要，移除附加元数据后以 OpenAI 兼容的图片消息发送。结果中的 `evidence:[0]` 指向这张图片。证据不足时允许 `answer:null` 和空证据数组。

返回前、重复请求和查询 `get_operation` 时均重查权限、摘要与期限。撤销或过期后拒绝读取，重试不会再次调用模型。本地推理回执不保存图片。已送达的结果和原持有方的素材需要分别管理。

## 来源核验

有证据要求的判断与字段提取默认要求供应端返回 JSON 对象。支持 JSON Schema 的推理端可按上面的配置启用 `structured_output: json_schema`，将候选值和材料序号传入解码约束。提取时允许缺项，不强迫模型填入没有依据的内容。响应仍需经过本地校验，越界序号、重复引用及无对应字段的引用标为 `invalid_output`。已有请求的回执不会触发二次推理。模型指出的序号只表示它选择了这份材料，事实是否成立仍由调用者核对。
