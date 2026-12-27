# 第一次为 DevOps 创建 GitHub App

公开仓库可以匿名接入。个人访问私有仓库时可在[账号页登录](README.md#个人账号和后台任务)。要让 DevOps 在退出个人账号后仍可读取获准的仓库，请使用 GitHub App。

<a id="devops"></a>
## 从 DevOps 管理台绑定

使用 Manager 内置服务时，在 **设置 → GitHub App 绑定** 添加个人或组织授权。个人账号与多个组织的授权可以并存。添加组织时填写组织登录名，在 GitHub 确认创建、安装与仓库范围。建议仅选所需仓库。请在十分钟内用原浏览器完成跳转。若需组织审批，请等组织所有者批准后回到原授权继续。

在添加应用时粘贴 `https://github.com/owner/repo`。管理台自动核对仓库所属账号或组织及读取权限。若从这里跳转授权，浏览器仅暂存仓库地址。返回后请重新核对构建设置，手动预览并确认登记或发布。

新增授权按 GitHub 当前安装范围逐仓核对，调整范围请到 GitHub 安装设置。旧版授权保留原范围上限，需在原记录重新确认后才跟随安装范围。断开只停止本站后续使用这一项，其他授权、已有版本与部署不变。

<a id="managed"></a>
### Manager 内置模式

带有内置绑定服务的 Manager 按需运行 [managed.py](managed.py)，使用系统的 `openssl` 命令签名，无需单独安装 Python 依赖或启动服务。入口应通过 HTTPS 提供管理台，保留 `/github/callback` 的查询参数，并关闭该路径的查询串日志。本机调试也支持 HTTP 回环地址。

每个 Manager 通过 `--origin` 传入管理台来源，通过 `--state` 指定本站的持久化私有目录。各副本应共享同一目录和来源。Linux 下目录须归运行账户所有且仅该账户可访问。请完整保留该目录，禁止向构建容器或 Agent 开放。

| 相对 `--state` 的路径 | 用途 |
| --- | --- |
| `manager/` | 各副本沿用的管理和读取密钥 |
| `apps/<id>/registration/`、`apps/<id>/installation.sqlite3` | 每个新增授权独立的应用密钥、注册信息与安装记录 |
| `registration/`、`installation.sqlite3` | 升级前已有的注册与安装记录，原位保留 |
| `registering-<hash>/` 或旧版 `registering/` | 注册中转目录。若创建中断，先核对 GitHub 侧应用和本机密钥，再处理未完成的注册 |

升级前尚未完成的回调不能继续使用。请等各副本升级完成，从管理台重新发起授权。若已有注册，请在原记录上重新确认。不要重放旧回调或重复创建已有应用。

子进程在 `127.0.0.1` 上使用临时端口，启动后向标准输出写入一行 JSON，仅包含 `base_url`、`read_key_file` 和 `control_key_file`。Manager 保持标准输入管道打开，关闭管道即结束子进程。

### 外接独立 broker

此方式沿用外置 broker 的单份安装配置和明确批准的仓库范围。需要同站点同时管理多个所有者时，使用上面的 Manager 内置模式。

在受信宿主的 `github-use` 目录准备 Python 3.11+。下例假设 Manager 和 broker 共享回环网络，使用默认本机或 Compose 管理台身份 `operator`。把网址换成浏览器访问管理台的准确来源，包含非默认端口，不含路径。使用 HTTPS，本机调试也可用 `http://127.0.0.1:端口`。

```sh
python -m pip install -r requirements.txt
python -B web_manifest.py --out "$HOME/.loom-devops-github" --origin https://devops.example.org --admin operator
python -B broker.py --config "$HOME/.loom-devops-github/broker.json"
```

- `--out` 指向仓库外的新目录，已有目录不会被覆盖。Windows 需使用 3.11.10+、3.12.4+ 或更高系列。生产环境需让 broker 持续运行并持久化该目录。
- `--admin` 指定可绑定、解除和读取仓库的 DevOps 身份。自建站点按实际身份填写，省略时为 `admin`。`--reader` 可额外指定只能查看状态、核对和读取已授权仓库的身份。两个参数均可重复使用。DevOps 的应用、构建和部署权限仍分别生效。
- 将 Manager 的 `LOOM_GITHUB_BINDINGS_FILE` 指向生成的 `manager/bindings.json` 绝对路径。已有配置时保留原有身份和服务映射，核对共用的 `base_url` 与服务名 `site-release` 后再合并。所有副本共用同一个 broker，入口要转发 `/github/callback` 并保留查询参数。关闭该路径的查询串日志。
- 容器部署时可在生成配置时增加 `--manager-dir /run/loom-github`，只将生成的 `manager` 目录只读挂载到该路径。若 Manager 无法访问宿主回环地址，请用受信的 HTTPS 内网代理连接 broker，生成配置时加 `--base-url https://github-broker.internal.example.org`。broker 默认监听 `127.0.0.1:8765`，可用 `--port` 更改端口。不要将 broker 暴露在公网。
- `manager` 内有不同的管理和读取密钥。仅将其交给受信管理服务。执行构建的容器和 Agent 不可挂载这些文件。应用私钥与 GitHub 客户端密钥保存在 broker 独占的 `state/registration`，不得挂载到 Manager。

本站首次创建使用 [GitHub App Manifest](https://docs.github.com/en/apps/sharing-github-apps/registering-a-github-app-from-a-manifest)。创建后中断时，先返回设置页检查状态。如果 GitHub 已创建应用而本站未完成保存，先核对 GitHub 的 Developer settings 和 broker 私有目录。若有 `state/registering`，在管理员确认未完成的注册和密钥已妥善处理前不要重复创建。已有 App 的站点可以按 [broker 说明](README.md) 预设安装信息。

## 使用独立本机向导

向导会创建一个由你或组织拥有的私有 GitHub App。你在 GitHub 页面确认创建、安装和选仓。在自己的受信电脑上操作，不必复制 GitHub 令牌、手动下载私钥或设置公网回调。整个过程使用 GitHub.com。组织可能要求由组织所有者审批。

**同一个 GitHub App 可以支持多个仓库和多个部署，无需为每个仓库重新创建。** GitHub 的安装范围决定 App 最多能访问哪些仓库。启动向导时的 `--repos` 决定本站后台服务获准读取哪些仓库。例如，App 已安装到整个组织，命令只写 `--repos my-site`，生成的服务就只能读取该组织的 `my-site`。

**已选 All repositories，但旧向导未能保存配置？** 如果注册目录内已有 `app.pem` 和 `registration.json`，尚未生成 `broker.json`，请保留原安装，关闭旧向导后用更新版运行 `python -B register.py --resume`。若使用过 `--out`，请附上原目录。返回本机页面核对并保存即可。

## 1. 选定仓库，启动向导

使用将来运行 broker 的电脑和账户。进入已安装的 `github-use` 目录，或源码里的 `apps/github-use`。关闭命令录屏和共享屏幕。准备 Python 3.11+ 并运行一次依赖安装。

```sh
python -m pip install -r requirements.txt
```

Windows 请用 Python 3.11.10+、3.12.4+ 或更新系列，以便[创建受当前用户和管理员保护的目录](https://docs.python.org/3.12/library/os.html#os.mkdir)。

**组织管理员**为官方 DevOps、OIS 和 RA 准备本地构建时可使用下例。后两个项目需要读取固定提交的 `loom-core`。

```sh
python -B register.py --org wyw-ai --repos loom-devops-use loom-oi loom-remote-agent loom-core
```

如果只需要 DevOps 自身的更新，保留 `--repos loom-devops-use` 即可。使用自己的组织时，把 `wyw-ai` 和仓库名换成真实值。

**个人仓库**请把 `alice` 换成你的 GitHub 登录名，把 `my-site` 换成仓库短名。

```sh
python -B register.py --user alice --repos my-site
```

| 要做的事 | 命令调整 |
| --- | --- |
| 从现有 GitHub Actions 运行直接取工件 | 末尾加 `--actions`。读取普通源码和已经发布的 Release 文件无需此项 |
| 这台机器上已有 broker | 用 `--out` 指定一个全新的仓库外私有目录，另用 `--port 8766` 选择空闲端口，避免覆盖已有配置 |
| 浏览器无法自动打开 | 末尾加 `--no-browser`，把终端显示的本机网址粘贴到这台电脑的浏览器地址栏 |

一次向导可在 `--repos` 中列出同一所有者的 1 至 100 个仓库。GitHub 上的安装范围可以更大。仓库名之间用空格分隔，不写网址、所有者前缀或令牌。不要发送向导链接、浏览器地址栏截图或密钥文件。

## 2. 在 GitHub 确认创建和安装

1. 核对本机页面显示的所有者、仓库和权限。点击 **前往 GitHub 创建应用**。如果 GitHub 要求登录，请在 GitHub 完成。
2. 确认是正确的个人账号或组织。可修改应用名称，点击 **Create GitHub App**。GitHub 会转回本机向导。请使用同一浏览器，保持终端运行。
3. 点击 **打开安装页**。选择 **Only select repositories** 时，至少勾选 `--repos` 中的全部仓库。也可以选择 **All repositories** 覆盖该账号下的所有仓库。只授予 Metadata 和 Contents 的读取权限。命令包含 `--actions` 时还会请求 Actions 读取权限。核对后点击 **Install**。
4. 回到本机标签页，点击 **安装完成，核对并保存**。出现 **已核对安装并保存配置** 后可关闭标签页。如果已申请组织审批，等管理员批准后再点。若已安装到所有仓库，保留现有安装即可。

注册采用 [GitHub 官方 Manifest 流程](https://docs.github.com/en/apps/sharing-github-apps/registering-a-github-app-from-a-manifest)。[安装页](https://docs.github.com/en/apps/sharing-github-apps/sharing-your-github-app)在新标签页打开，不需要留下永久回调。向导通过 [GitHub 安装查询](https://docs.github.com/en/rest/apps/apps#get-a-repository-installation-for-the-authenticated-app)核对所有者、应用、权限和清单中的每个仓库。漏选、仓库名错误、安装暂停或权限不符时，先修正再核对。安装范围内的其他仓库不会自动加入本站白名单。

## 3. 启动 broker，接入 DevOps

默认文件夹在当前用户主目录的 `.loom-github-use` 内。终端会显示正确的启动命令。Windows PowerShell 示例中，先在一个终端保持 broker 运行。

```powershell
python -B broker.py --config "$HOME\.loom-github-use\broker.json"
```

在启动 DevOps 的终端设置下列环境变量，然后使用该站点的正常启动方式。已运行的受管服务应在服务配置中设置变量，并按站点流程重载。

```powershell
$env:LOOM_GITHUB_BINDINGS_FILE = "$HOME\.loom-github-use\bindings.json"
```

Linux 或 macOS 可用下列命令，第二条在启动 DevOps 的终端执行。

```sh
python -B broker.py --config "$HOME/.loom-github-use/broker.json"
export LOOM_GITHUB_BINDINGS_FILE="$HOME/.loom-github-use/bindings.json"
```

在 DevOps 中将应用的后台来源授权绑定为 `site-release`，再检查一次目标仓库的版本。确认能读到预期提交。这个步骤不触发构建或上线。只有服务进程能访问同一台机器的 `127.0.0.1` 时，示例配置才能直接使用。容器、远程站点和其他操作系统账户需要管理员另行配置安全传输与服务文件权限。不要直接将本机端口暴露到公网。

| 文件 | 交给谁 |
| --- | --- |
| `app.pem` | 只留给 broker 和注册向导。私钥可代表整个应用，不能交给 DevOps、Agent、构建任务或用户页面 |
| `registration.json` | 向导恢复用。含应用标识、安装目标和仓库清单 |
| `broker.json` | 由 broker 读取，记录安装 ID、仓库和动作上限 |
| `bindings.json`、`site-release.key` | 只给授权的 DevOps 服务进程读取。后者是本机调用密钥 |

已有 `LOOM_GITHUB_BINDINGS_FILE` 时请保留原有映射。只有在指向同一个 broker 时，才将新配置的 `services.site-release` 项并入原文件。向导不会改写正在运行的服务、已有账号或部署。

## 扩展到其他仓库

已有后台配置时，直接复用同一安装。以给 `example` 组织的 `my-site` 和 `api` 两个项目部署为例。

1. 在 GitHub 检查原安装。选择了 **All repositories** 时通常无需调整。选择了 **Only select repositories** 时，把缺少的仓库加入该安装，等待必要的组织审批。
2. 由本站管理员编辑 `broker.json` 中 `id` 为 `site-release` 的那一项。保留已批准的仓库，加入新仓库的完整名称。例如 `"repositories": ["example/my-site", "example/api"]`。不要填 `*`。保存后 broker 在下一次请求时重读。仅修改 GitHub 安装或 `registration.json` 不会改变本站授权。
3. 在 DevOps 中为新项目绑定 `site-release`，逐仓检查版本，确认能读取预期提交。每次读取时 broker 只为目标仓库和所需动作申请临时令牌。共享这个服务标识的调用方都能在同一白名单内取件。若项目之间需要隔离，请复用安装 ID，给各项目分别配置独立主体、密钥、仓库清单和服务映射，详见[后台任务配置](README.md#个人账号和后台任务)。

## 中断、撤销和个人登录

- 向导只监听本机随机端口，30 分钟到期。若已完成注册，且目录中有 `registration.json` 和 `app.pem`，运行 `python -B register.py --resume` 继续安装。自定义目录需再加同一个 `--out`。
- 如果在 GitHub 创建后没有回到向导，先到该所有者的 **Settings → Developer settings → GitHub Apps** 核对是否已经创建。不要重复提交旧回调。如果密钥未保存，按组织流程处理未完成的应用并撤销未受管私钥。
- 要暂停服务读取，移除本站对应的调用密钥或主体。要从源头撤销，请在 GitHub 的安装设置撤掉仓库或卸载应用。怀疑文件泄露时撤销并轮换 GitHub App 私钥及本机调用密钥。
- 本向导只生成后台安装身份。要另行支持个人账号登录，请在应用设置中[开启 Enable Device Flow](https://docs.github.com/en/apps/maintaining-github-apps/modifying-a-github-app-registration)，按[个人账号说明](README.md#个人账号和后台任务)新增独立主体。不要把 `site-release.key` 当成个人登录密钥。
