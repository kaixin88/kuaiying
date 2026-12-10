# 第三方组件

## 内置搜片服务（PanSou）

`fnos/package/app/pansou/pansou-linux-amd64` 与 `pansou-linux-arm64` 由开源项目 PanSou 构建（https://github.com/fish2018/pansou ，MIT License，Copyright (c) 2025 fish2018），许可证随包放在同目录 `LICENSE`。

相对上游原版只做了一处改动：HTTP 服务的监听地址由硬编码的 `":" + PORT`（等价 0.0.0.0）改为默认绑定 `127.0.0.1`，只有显式设置环境变量 `PANSOU_HOST` 时才使用其他地址。原因是这个内置服务没有鉴权，安装到 NAS 后不应在局域网上提供匿名访问入口。改动细节与构建命令见 `fnos/package/app/pansou/NOTICE`。

## 光鸭网盘客户端


`nas/vendor/guangyapan/` 是随旧运行环境提供的光鸭网盘客户端运行包，用于调用光鸭官方授权、文件和分享接口。仓库保留其原始程序与说明，相关权利归原提供方所有；本项目不将该部分声明为自行开发。

## 百度密码登录参考

百度密码登录流程参考 DecryptLogin 的百度网盘登录实现（作者 CharlesPikachu，MIT License）：
https://github.com/CharlesPikachu/DecryptLogin

本项目只保留登录所需流程，并明确处理图形验证码和二次验证提示。
