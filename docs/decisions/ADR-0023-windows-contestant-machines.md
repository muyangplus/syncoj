# ADR-0023：Windows 考试机，自带 Python、以选手账号运行

**状态**：已锁定（2026-12）

## 背景

- 有的省 CSP 第二轮用 Windows 考试机，代码常放在 D 盘。
- Agent 原来只支持带 systemd 的 Linux；升级、注册、卸载都靠 root 单元与 sudo 之外的交接目录（[ADR-0009](ADR-0009-registration-is-a-root-unit.md)、[ADR-0012](ADR-0012-remote-uninstall-authorization.md)）。

## 决定

| 项 | 决定 |
|---|---|
| 系统 | Windows 10 及以后的 64 位 |
| Python | 安装目录里放一份官方嵌入版，不登记、不改 PATH；由服务端下载一次后转发 |
| 运行身份 | 选手登录账号、普通权限，登录后运行 |
| 特权步骤 | SYSTEM 的计划任务，经同一个交接目录与同一套验签 |
| 代码 | 同一个 `install.py` 与同一个 Agent 包，Windows 只覆盖和系统打交道的步骤 |
| 位置 | `%ProgramFiles%\AlgoGauge\agent` |

## 后果

- 选手注销或没登录时 Agent 不在线。
- 升级、卸载的请求最多等一分钟才处理（计划任务最短每分钟一次）。
- 选手用管理员账号登录的机器上，防不住选手改动 Agent。
- 嵌入版 Python 的版本要由我们跟着更新，换版本要重跑安装命令。

## 被否决的替代方案

- **做成 Windows 服务**：服务在会话 0 里跑，找不到登录选手的桌面，还得以 SYSTEM 读写选手目录；标准库也写不了服务。
- **用机器上已有的 Python，或装一份到系统里**：选手环境里多出或少了一个 Python 会影响考试。
- **打包成 exe**：多一套构建与签名，升级包不再是同一个；未签名的 exe 更容易被杀毒软件拦。
- **每台机器自己去外网下载 Python**：考场常常不通外网。
- **放在 ProgramData**：普通用户能抢先建目录。
