# build-use 构建节点

[接入目标](../../docs/spec/goals/build-use.md) · [动作、授权和重试](../../docs/spec/reference/build-use.md)

用已安装 Git、Python 3.10+ 和项目工具链的主机执行本地批准的配方。工作进程只依赖 Python 标准库。Registry 的 Linux 和 Windows amd64 包只包含 `app.yaml`、`worker.py`、`builds.py`。

## 配置一个节点

在可信构建账户下准备本地 Git 仓库，限制可以更新受信任分支或标签的人员。仓库同步和工具链安装由操作者管理。每次构建只接受指定本地引用当前指向的完整提交。节点不会把请求里的字符串拼成命令或从调用方提供的网址克隆仓库。

以下是 OIC 配置片段。示例仓库的 `scripts/build-windows.ps1` 须自行执行固定构建步骤，生成列出的新文件。按本机路径、实际仓库和已核对的 OIS 身份调整。

```yaml
ois:
  url: https://oi.example.org
  instance_id: ois_example
  credential_file: channel.key
app_config:
  build-use:
    state_dir: C:/build/state
    enabled: true
    capacity: 1
    recipes:
      desktop-win:
        repository: team/desktop
        checkout: C:/build/repos/desktop
        refs: [refs/remotes/origin/main, refs/tags/v1.0.0]
        command: [powershell.exe, -NoProfile, -File, scripts/build-windows.ps1]
        env:
          CARGO_TARGET_DIR: C:/build/cache/desktop
        outputs: [target/artifacts/desktop-setup.exe]
        timeout_seconds: 3600
```

* `state_dir` 为本实例独占的绝对路径，放在应用包和源仓库以外。`capacity` 为 1 至 32，默认 1。使用独占缓存的配方应保持 1。`enabled: false` 停止受理新任务。
* `command` 为固定参数数组，`env` 可省略。命令在新建的分离 HEAD 工作树根目录运行。超时按秒，默认一小时，最长一天。启动前后检查 HEAD 和受跟踪文件，允许行尾回车差异。
* `outputs` 列出 1 至 64 个相对路径，文件须新生成、非空、非软链接且仅一个硬链接。各文件名忽略大小写也要唯一，字符规则同任务号。输出不支持通配符。
* 构建脚本及其依赖会以构建账户权限运行。Git 工作树只隔离检出文件。请使用受限账户、独立缓存和私有状态目录，仅接纳可信代码。避免在脚本、依赖输出和配置中写入密钥。日志会交给获准的调用方。

## 安装和授权

在 OIC 中配置现有 Host、Channel 和固定部署身份。通过 Registry 安装已校验的包并以 `build-use` 同名运行，也可以仅将三个运行文件放进独立目录进行本机验收。Windows 示例为 `oic --config oic.yaml install C:/build/package/app.yaml --run --name build-use`。Linux 包的 Python 入口为 `python3`。

在 OIS 的对应 Channel 下为调用方单独授权。以下片段使用名为 `builder` 的现有通道。消费凭据与通道、管理员凭据分开管理。

```yaml
instance_grants:
  - channel: builder
    app: build-use
    access:
      credential_env: BUILD_CONSUMER
      require_https: true
    actions: [capabilities, build, status, cancel, logs, read_artifact]
```

用消费身份检查目录和 `capabilities`，确认主机、平台、工具和配方。用已核准的完整 SHA 调用 `build`，随后按[接口约定](../../docs/spec/reference/build-use.md)检查状态、日志与制品。只有 OIS 调用上下文能提供工作进程要求的身份。

## 验证与恢复

在本仓库根目录执行 `python -B -m unittest discover -s apps/build-use`。测试使用临时仓库和独立状态目录。发行流程见[打包清单](../../scripts/registry/package.py)和[工作流](../../.github/workflows/registry.yml)。

升级前停止派发并等待 `busy` 归零。保留原包、私有配置和状态。更改 `app_config` 后需重启对应 OIC。验证未通过时恢复原包和配置。命令异常中断后，先确认没有遗留构建进程，再核对 `git worktree list` 与本任务的状态目录，只清理由该任务创建的遗留工作树。制品和完整日志保存在本机，需按站点留存期清理。移除任务记录后该任务号失去重试保护。
