# 查询默认分支的提交号

假设要记录一次构建采用的 GitHub 版本。选定同时开放 `inspect` 和 `resolve` 的实例，两次查询都用这个实例。将示例中的 `example/project` 换成获准访问的仓库全名。

## 核对仓库

调用 `inspect`，传入所有者和仓库名组合成的 `repository`。

```json
{"repository":"example/project"}
```

核对返回的 `repository` 和 `default_branch`。例如默认分支可能是 `main`。收到 `ACCESS_DENIED` 时请管理员检查当前实例的仓库授权，查询参数中无需填写凭据。

## 记录提交

调用 `resolve` 获取默认分支此刻指向的提交。

```json
{"repository":"example/project","ref":"HEAD"}
```

如需复查某次发布，可将 `ref` 换成对应的标签。记录响应中的 `repository` 和完整的 40 位 `commit`。分支后续可能前移，再次核对同一版本时可将这个提交号直接用作 `ref`。
