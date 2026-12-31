# 交付应用说明

应用通过 app.yaml 的 docs.index 引用包内 docs/index.yaml。索引列出 documents，每篇有稳定 id、title 和相对索引的 file，可附 summary、keywords 和限可见成员 actions。打包只取固定提交中明确列出的常规文件，并保留相对目录。运行时由 OIC 复核清单和成员。示例、目录和正文不包含安装凭据或本地配置。

消费端通过 OI 的 oi_docs 按 app、target 和 doc 读取。没有随包正文时保留真实 Action 契约查询，应用无需实现通用搜索。
