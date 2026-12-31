# 通用 OIApp 的部署和托管边界

同一仓库可分别发布网关管理、GitHub 读取适配器和独立授权服务。已安装包按原生命周期维护，选择一项发布不影响其他 Host、网关或安装授权。

[build-use 构建节点](../../../spec/goals/build-use.md) 由构建机的 OIC 独立安装，编排器通过 OIS 授权发现合适的机器，按本机批准的配方构建指定提交并取回可校验的制品，无需给节点授予部署权限。

构建节点交付可校验的文件和执行记录。站点将构建与应用关联，记录制品、固定 Release，并按需部署或分发。节点无需 Registry 发布授权，也不决定下载公开范围。见[制品交接](../../../spec/reference/build-use.md#handoff)。

[应用部署约定](../../../spec/reference/application-deployment.md)

## 应用文档发现

应用作者能把少量说明和范例随对应版本交付给任何 OI 消费者。未提供说明时仍能查到已开放操作的真实契约。 [Spec](../../../spec/reference/documentation.md)
