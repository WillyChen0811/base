# base

零业务依赖的基础模块集，按语言分三个包：`py/`（pybase）、`js/`（jsbase）与 `go/`（gobase）。
所有项目相关的默认值都由调用方在自己的项目里传入，本仓库只提供机制。

项目约定与易踩坑点见 [CLAUDE.md](./CLAUDE.md)。

## pybase

RPC 底座、内存盘、AI 客户端、docx 写作、表格读取、SMB、加密、CDP/Playwright 纯函数、
Word→PDF 转换。详见 [py/README.md](./py/README.md)。

## bizcore

`py/bizcore/`：websubmit 与 XXYI 原样共用的业务模块（原 `shared`/`filecore`/`doclib` 下的同名模块，按 `bizcore.<原模块名>` 放），
随 `py/` 一起安装。与 pybase 的边界：bizcore 可以带业务规则、可以引用 pybase；pybase 保持零业务依赖，不得引用 bizcore。

## jsbase

Electron 版本↔能力台账三层设计 + Electron/代理运行时地基。纯 Node 内置模块，
`node-forge` 是唯一运行时依赖。详见 [js/README.md](./js/README.md)。

## gobase

应用内 WireGuard（多条隧道并存、不动系统路由）、经隧道的 SSH 终端与本地 SOCKS5 代理。
纯 Go，可交叉编译到 macOS 与 iOS。详见 [go/README.md](./go/README.md)。

