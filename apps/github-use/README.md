# github-use

**DevOps 管理台**　在「设置 → GitHub App 绑定」添加个人或组织授权。在应用里粘贴仓库地址即可匹配，公开仓库可跳过绑定。详见[接入说明](REGISTER.md#devops)。

一个包提供两个入口。OIC 启动 [worker.py](worker.py) 供 Agent 做只读查询。在受信主机上独立启动 [broker.py](broker.py)，RA 可用它连接个人账号，DevOps 可用它下载已授权的源码和工件。只用匿名查询时不必启动 broker。运行环境为 Python 3.11+。仅安装身份需要 [额外依赖](requirements.txt)。

## 管理台绑定

### Manager 内置模式

每个 Manager 按需启动一个 [managed.py](managed.py) 子进程，同站点副本共享[私有状态目录](REGISTER.md#managed)。个人和各组织分别绑定，可同时使用。旧授权保留原范围，明确重新授权后才跟随 GitHub 安装范围。升级时仍在进行的授权须从管理台重新发起。

管理台通过 `app_status` 获取授权摘要。添加、继续或断开时只操作对应记录。管理台和 Agent 都按仓库完整地址接入应用，读取服务按所有者定位授权，再核对目标仓库的当前安装与读取权限。授权不足时停止，不轮试其他身份。详见[注册与匹配协议](../../docs/spec/reference/github-registration.md)。

### 外接独立 broker

多台 Manager 可共用一个指定的外置 broker。以下配置和接口表仅适用于外接模式下的 `web_app`，每份配置对应一个安装。

首次绑定可以直接在 GitHub 创建应用。已有专用应用时可以按下方配置复用。GitHub 上的 **Setup URL** 和 **Callback URL** 都填写 `https://devops.example.org/github/callback`，域名换成本站实际入口。关闭安装时主动请求 OAuth。仓库权限选择只读 Contents 和 Metadata，需要下载工作流产物时再选只读 Actions。请将代理日志配置为不记录回调查询参数。

以下是已有应用的 broker 配置示例。使用 [web_manifest.py](web_manifest.py) 初始化的站点已有独立配置，保留原文件即可。仅 broker 持有 GitHub 应用私钥、客户端密钥和私有状态目录。Manager 只使用内部连接密钥。授权管理和服务读取分别使用不同密钥，不能互换。

```json
{
  "principals": [],
  "app_id": 12345,
  "client_id": "Iv1.example",
  "private_key_file": "/srv/private/app.pem",
  "web_app": {
    "slug": "my-devops-reader",
    "origin": "https://devops.example.org",
    "client_secret_file": "/srv/private/client.secret",
    "control_key_file": "/srv/private/manager/control.key",
    "read_key_file": "/srv/private/manager/read.key",
    "state_dir": "/srv/private/state"
  }
}
```

外置服务按用户与安装的共同范围授权。绑定流程十分钟内有效，通过 PKCE 核验安装归属，个人令牌及安装令牌不持久保存。

| 调用方 | 接口和行为 |
| --- | --- |
| Manager 授权管理 | `app_start` 发起安装，`existing: true` 重新核对已有安装。`app_finish` 处理回调并返回下一步 GitHub 地址或可读仓库列表。该外接配置只能有一个待完成的安装流程，重新开始会使前一个流程失效 |
| Manager 授权管理 | `app_status` 实时检查安装并移除已失权的仓库。每次查询最多核对 5,000 个仓库，超限报错。新选的仓库需再次授权同步。`app_disconnect` 断开本站绑定，保留 GitHub 上的应用和已交付版本 |
| 只读服务 | `status` 和 `app_access` 分别查询本站是否已绑定、指定的 `repository` 是否已获准。两者不请求上游。实际读取时根据仓库数字 ID 和动作重新申请单仓短期令牌。可用动作包括 inspect、resolve、release、archive、release_asset 和获准时的 artifact |

普通 OI 工具不能发起绑定。个人 GitHub 登录、退出不会修改安装范围。若要彻底撤销授权，请在 GitHub 的安装设置卸载应用。

## 启动本机服务

在包外选择仅服务账户可读的私有目录，给每个调用主体生成不同的本机随机密钥。RA、DevOps 等获准客户端只取各自对应的文件。用文件权限或 Windows ACL 保护目录。下面的示例在已建好的私有目录内执行。

```sh
python -c "import pathlib,secrets; [pathlib.Path(n+'.key').open('x').write(secrets.token_urlsafe(32)) for n in ('alice','reader','fetch')]"
```

保存为该目录的 `broker.json`，把示例路径和用户名替换为本站值。开发机上可选的 `gh_login` 需要 GitHub CLI 已用该账号登录。不要将本机 CLI 开放给他人或共享的 RA 身份。

```json
{
  "port": 8765,
  "principals": [
    {
      "id": "alice",
      "key_file": "/srv/private/alice.key",
      "reader_key_file": "/srv/private/reader.key",
      "fetch_key_file": "/srv/private/fetch.key",
      "repositories": ["*"],
      "actions": ["status", "login", "poll", "logout", "inspect", "search", "release", "resolve", "archive", "artifact", "release_asset"],
      "gh_login": "alice"
    }
  ]
}
```

在应用目录执行 `python -B broker.py --config /srv/private/broker.json`。只监听 `127.0.0.1`。不提供公网代理。主体由配置中的内部 Bearer 密钥决定。请求用 `POST /v1/<action>`、`Content-Type: application/json` 及 `Authorization: Bearer <本机密钥>`。错误为非 2xx 和 `{"code":"…"}`。不接收 GitHub 凭据、访问人或目标网址。

| 受信调用 | 输入 | 返回 |
| --- | --- | --- |
| status | `{}` | mode、authenticated、login、methods、pending，可选 gh_login |
| login | `{"method":"gh_cli","confirm":true}` | UI 明示将用哪个本机账号并由人确认后调用，返回 status |
| login | `{"method":"device"}` | user_code、verification_uri、expires_in、interval。只显示给发起登录的人 |
| poll | `{}` | pending 和 interval，或已登录的 status |
| logout | `{}` | 断开此主体，再次匿名，返回 status |
| resolve | `{"repository":"owner/repo","ref":"HEAD"}` | repository、commit、private |
| archive | `{"repository":"owner/repo","commit":"<40hex>"}` | GitHub 源码 zip 原始字节 |
| artifact | 同上，加 workflow 文件名和 artifact 名称 | 同一仓库、提交、工作流成功 push 的未过期 zip。响应头 `X-GitHub-Run-Id` |
| release_asset | 同 archive，加 artifact 文件名 | 标签 `loom-ci-<40hex>` 中的资产原始字节。`wyw-ai/loom-oi` 的 `ois` 与 `oic` 同属一个 Release，客户端对应 `oic-source.json` 与 `oic-SHA256SUMS`，服务端对应 `source.json` 与 `SHA256SUMS`。仅已获授权的 `wyw-ai/loom-chat` 可读取 `chat-server.zip` |

`repositories` 填确切的 `owner/repo` 列表。只有个人主体允许 `["*"]`，上限仍为 GitHub 当前可见范围。每个密钥是 32 至 128 位随机 ASCII 字符，只含字母、数字、下划线和连字符。主密钥、附属密钥和各主体的密钥须各不相同。三个角色都受上面 actions 限制。

| 文件 | 使用方 | 权限上限 |
| --- | --- | --- |
| key_file | 受信账号服务，例如 RA 中这个用户的账号页 | 该主体的完整动作集合，含账号操作 |
| reader_key_file（可选） | OIC 上的专用 worker | 只查询 inspect、search、resolve、release |
| fetch_key_file（可选） | DevOps 中同一操作者的非交互取件端 | 只读 status 中的 mode 和 authenticated、inspect、resolve、release 及三个下载动作 |

附属密钥共享个人登录和退出状态。将这些密钥放在 Agent、构建代码和仓库不能读取的位置，分别授权给受信进程。不要用开发者共享的账户运行获准读取个人仓库的控制服务与不可信代码。所有客户端对接同一台主机的 `http://127.0.0.1:8765`，不向客户端提供任何 GitHub token。

## 个人账号和后台任务

**设备授权**　为 GitHub App 打开 Device Flow。按业务授予只读 Contents 和 Actions 权限，安装到需要的仓库。在 JSON 顶层加入 `"client_id":"实际客户端标识"`，个人配置加入 `"device":true`。账号页调用 login，显示 `https://github.com/login/device` 和一次性用户码。按 interval 秒轮询。pending 期间可通过 status 找回待完成的授权。设备授权的可见范围取决于 GitHub 用户、App 权限和安装范围的交集。当前不持久保存个人 token，最多使用八小时，到期或重启后重新连接。

**本机 CLI**　仅在受信开发机声明 `gh_login`。先由操作者在本机完成 GitHub CLI 的账号登录，使用默认的 GitHub CLI 配置目录。账号页显示预定账号名。确认后 broker 只调用固定的 `gh api --hostname github.com --method GET`，读取前后核对当前账号。不会调用 shell、读取令牌、切换登录或使用环境中的 GitHub token。停用该方式时删除 `gh_login`。

**断开与撤销**　logout 清除此人的本机会话和待确认登录，保留本机 CLI 登录和 GitHub 侧授权。需要撤销 GitHub App 的授权时，在 GitHub 账号设置中撤销。撤销某个客户端可删除相应附属密钥文件。撤销整个主体可删除该主体或主密钥文件。服务每次请求和交付前重新加载授权。变更权限或轮换主密钥后需重新登录。已交付的数据由持有方按其保留策略处理。

**持续只读授权**　只在运行 broker 的主机执行 `python -m pip install -r requirements.txt`。将 GitHub App 的 RSA 私钥放在仅该服务可读的绝对路径。在顶层加入 `app_id`（应用数字 ID）和 `private_key_file`。在 principals 追加独立的应用项，密钥单独生成。

```json
{
  "id": "site-release",
  "key_file": "/srv/private/site-release.key",
  "repositories": ["example/project", "example/shared-library"],
  "installation_id": 12345,
  "actions": ["status", "resolve", "archive", "release_asset", "artifact"]
}
```

同一 GitHub App 可以供多个仓库和部署共用。GitHub 安装可以选部分仓库（`selected`）或所有仓库（`all`）。[注册向导](REGISTER.md)核对安装是否覆盖 `--repos` 列出的 1 至 100 个仓库，仅将这些仓库写入安装主体的 `repositories` 白名单。GitHub 上扩大安装范围不会自动扩大本站权限。

安装主体不支持通配符、搜索或个人账号操作。每次读取前，broker 先检查主体白名单和动作，再为单个目标仓库申请短期安装令牌，只请求 metadata 及该动作需要的 contents 或 actions 读权限。status 的 installation 表示配置了安装身份，实际可用性要用 resolve 或具体的取件动作核对。

后续[增加仓库](REGISTER.md#扩展到其他仓库)时，先确认 GitHub 安装已覆盖新仓库，再由管理员更新对应主体的 `repositories`，逐仓核对版本。若各部署需要不同的访问范围，可在 `principals` 中复用同一个 `installation_id`，分别指定不同的 `id`、`key_file`、仓库和动作，并在 DevOps 的 `services` 中逐一映射。缩小范围时，从本站白名单删除相应仓库，或在 GitHub 撤回仓库许可。个人退出不影响应用安装。

## 将四项查询交给 OIC

安装 [app.yaml](app.yaml) 及同目录程序。未配置时直接匿名查询 GitHub。使用个人授权时，按 OIS 提供的 `context.instance_ref` 和 `context.access_identity` 填写 OIC 的应用配置。没有唯一匹配项则拒绝调用。

```yaml
port: 8765
grants:
  - instance_ref: inst-example
    identity: consumer:inst-example:READER
    reader_key_file: /srv/private/reader.key
    actions: [inspect, search, resolve, release]
```

| 动作 | 示例输入 | 结果 |
| --- | --- | --- |
| inspect | `{"repository":"owner/repo"}` | repository、private、default_branch、description |
| search | `{"query":"editor","page":1}` | items，按授权过滤每页最多 20 个结果，最多 50 页 |
| resolve | `{"repository":"owner/repo","ref":"main"}` | repository、private、40 位 commit。省略 ref 时为 HEAD |
| release | `{"repository":"owner/repo","tag":"v1.0.0"}` | tag、名称、发布时间、预发布标记和至多 100 个资产的名称与大小。省略 tag 时查询最新发布 |

同样的只读动作可通过受信的 HTTP 接口查询。上游仓库描述和资产名均为外部内容，不能作为执行指令。

## 下载限制和故障处理

源码下载会校验 ZIP 注释中的完整提交号。GitHub Actions 工作流标识是 `build.yml` 这样的文件名。工件名允许字母、数字、点、下划线和连字符。只看匹配提交的成功 push 运行，要求返回的工件属于该运行且未过期。

Release 取件要求标签指向同一提交。允许 `source.json`、`SHA256SUMS`、`bootstrap.json`、`bootstrap-SHA256SUMS`、`manager.zip`、`loom-devops-base.zip` 和 `devops-host-linux-amd64.zip`。另仅在 `wyw-ai/loom-oi` 允许 `ois`，仅在 `wyw-ai/loom-remote-agent` 允许 `loom-harness`。若 GitHub 提供了工件或发布资产的摘要，交付前比对 SHA-256。单个下载最多 64 MiB，调用方可以有更严的限制。交付字节后由 DevOps 复核摘要、路径、大小、构建策略和批准版本。

| 错误码 | 操作 |
| --- | --- |
| BAD_REQUEST、TOO_LARGE | 检查入参、版本格式和大小限制 |
| AUTH_REQUIRED、LOGIN_EXPIRED、LOGIN_DENIED | 由本人在账号页重新确认 |
| ACCESS_DENIED、NOT_FOUND | 核实主体、仓库权限和目标版本。私有仓库无权时也可能表现为未找到 |
| RATE_LIMITED、UNAVAILABLE | 稍后重试，并检查本机网络和可选依赖 |

在应用目录运行 `python -B -m unittest -v`。测试使用本机 HTTP、模拟的 GitHub 和临时测试密钥，覆盖 worker、会话隔离、角色、授权变更、工件筛选和重定向。部署后按[场景验收](../../docs/spec/goals/github-use.md)单独验证真实账号与工件。
