# Loom OI Apps 规范

[应用文档发现](reference/documentation.md) · [Goals](goals/documentation.md)

[Windows 构建机工具包](goals/build-use.md) · [接口与验收](reference/build-use.md) · [Registry 版本化配方](reference/build-use.md#versioned)

[应用部署与共享依赖](reference/application-deployment.md)

[集合与发布边界](../../README.md) · [场景验收与交付目标](goals/inference-and-media.md) · [沙箱与共享桌面](architecture/sandbox.md)

以下是目标契约，包、权限和真机路径需要分别实现及验证。按手里的材料选入口。

| 手里有什么，要做什么 | 阅读入口 |
| --- | --- |
| 公开仓库匿名读，个人与组织授权并存，按仓库地址取件 | [账号与应用授权验收](goals/github-use.md) · [四项查询及受信服务](../../apps/github-use/README.md) · [注册与匹配](reference/github-registration.md) |
| 接管已有网关，独立运行或只委托部分规则给编排器 | [目标与验收](goals/edge-use.md) · [归属与八个动作](reference/edge-use.md) |
| 在独立主机上构建指定提交并取回安装包等文件 | [节点接入与验收](goals/build-use.md) · [六个动作和重试约定](reference/build-use.md) · [构建与交付的边界](reference/build-use.md#handoff) · [本机配方](../../apps/build-use/README.md) |
| 事件或程序要判断、生成、提取、向量化或排序 | [model-use 的七项调用](reference/model-use.md) |
| 在通话中听原声、结合画面理解现场，或检查原声不可用时的处理 | [连续感知与按需理解](architecture/inference-and-media.md#live-perception) · [联验](goals/inference-and-media.md#call) |
| 让模型自己选看一段音视频，核实它拿到了哪几帧、哪条音轨 | [输入组合与按需读取](reference/model-use.md#native-input) · [范围与缺口](architecture/inference-and-media.md#media-window) · [盖桥时喊停](goals/inference-and-media.md#bridge) |
| 已有录音、图片、视频或作品，需要取证、加工或准备播放 | [media-use 的十二项调用](reference/media-use.md) |
| 要取现场画面、接收音轨、播放指定作品或停声 | [device-media 的十一项调用](reference/device-media.md) |
| Worker Session 持续看现场、操作键鼠、接到改口后及时停手 | [观察与操作流程](architecture/inference-and-media.md#continuous-control) · [computer-use 的十三项调用](reference/computer-use.md) · [MC 盖桥验收](goals/inference-and-media.md#bridge-control) |
| Agent 用 Code Mode 学会观察和操作，在设备上连续运行 | [多种线索怎样合用](architecture/inference-and-media.md#combine) · [本地控制与停止](reference/computer-use.md#local-control) · [魔兽世界首次游玩验收](goals/inference-and-media.md#wow) |
| Code Mode 和 computer-use 在同一台或不同电脑，如何授权、取帧、停手和上报 | [执行位置与数据路径](architecture/inference-and-media.md#placement) · [设备侧联验](goals/inference-and-media.md#placement-trial) |
| 发布给规则、换执行机器、核对费用、撤销材料 | [调用身份、材料与回执](architecture/inference-and-media.md) |

独立安装各包，只发布部署支持的成员。`device-media` 表示设备媒体实例的接口，首期与 `computer-use` 共用端侧驱动。
