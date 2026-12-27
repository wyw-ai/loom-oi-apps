# 通用 OIApp 的部署和托管边界

[edge-use](../../../deploy/edge-use/deployment.yaml) 仅在目标网关获准的 OIC 上托管。先核对配置、持久状态、网关归属和授权范围。接管规则和改变流量仍需走应用自己的预览与确认。

[github-use](../../../deploy/github-use/deployment.yaml) 提供经 OIC 使用的查询应用，按仓库地址核对权限。[github-broker](../../../deploy/github-broker/deployment.yaml) 仅用于独立托管的 [broker.py](../../../apps/github-use/broker.py)，需要受信服务策略和私有状态。Manager 内置的授权进程由 Manager 管理，不另启动一份。匿名访问公开仓库无需额外部署 broker。

上面两个 OIC 应用引用环境的 `loom.oi/server`，各自核对承载 Host 和独立的调用身份。media-use、model-use 等设备侧包继续通过 Registry 发布、由 OIC 安装，不自动托管。验证时单独回滚查询应用，检查 GitHub 已有授权、网关策略及主机上的其他包均未改变。

[build-use](../../../apps/build-use/README.md) 由构建机的 OIC 独立安装。运行配方和构建状态留在节点，Registry 只交付通用程序。站点凭 OIS 的实例授权发现节点和取回制品。接入节点不授予站点部署权。
