# 第一次为 DevOps 创建 GitHub App

如果只想接入公开仓库，可以直接匿名使用。个人操作私有仓库时，可以走[账号页登录](README.md#个人账号和后台任务)。如果希望退出个人账号后 DevOps 仍能检查并下载指定仓库的版本，请使用本向导。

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
