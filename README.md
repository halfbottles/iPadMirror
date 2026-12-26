# iPadMirror · Windows 端近实时 iPad 镜像与操控

类似 QtScrcpy 的 iPad 操控方案，但针对 **未越狱 iPadOS 15.1 + TrollStore** 定制：不依赖 ADB，也不需要 Apple ID 每 7 天重签。

## 架构

| 层 | 组件 | 作用 |
|---|---|---|
| 设备端 | WebDriverAgent Runner v16.15.3（Appium 官方预编译，arm64 / iOS 15.0+） | 提供 `/screenshot`、`/wda/tap`、`/wda/dragfromtoforduration`、`/wda/pressButton`、`/wda/keys` |
| 签名 | `ldid -S` 假签 + `get-task-allow` + TrollStore 安装 | CoreTrust 永久签名，免 Apple ID 重签 |
| 电脑端 | `pymobiledevice3` | 挂载 DeveloperDiskImage、`usbmux forward 8100 8100`、`developer dvt xcuitest` 启动 WDA |
| 界面 | 本地 HTTP + MJPEG 流 + 浏览器操作台 | 实时画面、鼠标点按/滑动映射、Home/锁屏/音量/旋转/截图、快捷键 |

## 安装前置（只需一次）

1. 用 iPad 相机扫码安装 `WebDriverAgentRunner.ipa`（TrollStore 永久签名，**装完不会出现桌面图标**，属正常现象）。
   - 公网直链：`https://github.com/halfbottles/iPadMirror/releases/download/wda-runner/WebDriverAgentRunner.ipa`
2. 电脑保持 USB 连接 iPad，并已安装 iTunes / Apple Mobile Device USB 驱动。

## 启动

双击 `start.bat`，或在目录执行：

```
python server.py
```

浏览器会自动打开 `http://127.0.0.1:8766`。首次启动会自动挂载 DDI、转发 USB 端口并拉起 WDA，约 10–30 秒后出现画面。

## 操作

- **左键点击** → 点按；**按住拖动** → 滑动（时长按拖动距离自适应）
- 顶部工具栏：Home、锁屏/唤醒、音量±、旋转画面、帧率（5/8/12/16 fps）、保存截图、重连
- 快捷键：`H` Home、`R` 旋转 90°、`S` 保存截图、直接打字输入文本
- 旋转后坐标自动逆变换回 WDA 原始坐标系，无需手动换算

## 目录

```
iPadMirror/
├── server.py       # 主程序：WDA 桥接 + MJPEG 服务 + 内嵌操作台
├── start.bat       # 一键启动并打开浏览器
├── logs/           # usbmux-forward.log / wda-xctest.log 排障日志
└── README.md
```

## 已知限制

- 帧率取决于 A8 芯片与 WDA `/screenshot` 速度，实测约 6–12 fps（近实时，非 60fps 硬解码镜像）；空闲帧自动跳过重复推送以降低负载
- WDA 是 XCTest runner，锁屏、切 Wi‑Fi 开关等系统行为可能使其退出，点「重连」可自动重新拉起
- 若 iPad 休眠或自动锁屏，请先解锁；建议使用时把「自动锁定」设为「永不」
