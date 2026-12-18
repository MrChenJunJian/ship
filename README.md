# 发布助手

在 GitLab 和 Jenkins 之间自动完成多工程的合并、发布和 SQL 整理。

## 功能

- **任务管理**：每个任务有需求编号、需求名称、开发分支，可保存多个发布目标（测试环境、上线环境等）。
- **合并顺序**：用顺序块定义合并先后。块内工程一起合并，块之间等前一块的 CI 通过。没放进块的工程立即合并。
- **创建 MR**：可单个关闭，也可一键关闭。支持指派人。
- **发布**：合并后 5 秒触发 Jenkins。可手动加入没有代码改动的工程。
- **依赖工程**：标记后只合并、不发布。
- **Confluence 识别**：填页面 ID，自动读取需求编号、名称、开发分支和涉及工程，并提取 SQL（表结构、INSERT、UPDATE）。
- **复制**：工程名、目标分支、制品名、SQL 都可一键复制。

## 运行环境

- Windows、macOS 或 Linux
- Python 3.10 或更高版本
- Git（仅用于版本管理）

## 安装

启动脚本会自动检查依赖，缺了就自动安装，一般不用手动装。想提前装：

```
pip install -r requirements.txt
```

## 启动

- **Windows**：双击 `start.bat`。想要桌面图标，运行一次 `powershell -ExecutionPolicy Bypass -File make_shortcut.ps1`，之后双击桌面的「发布助手」。
- **macOS / Linux**：运行 `bash start.sh`，停止用 `bash start.sh stop`。
- 服务启动后，浏览器打开 http://127.0.0.1:5010。
- 首次使用，进「设置」填写 GitLab、Jenkins、Confluence 的地址和令牌。

关闭服务：在「设置」页点右上角「关闭服务」。

## 数据位置

- 数据库：`C:\Users\<用户>\.ship-assistant\ship.db`（macOS / Linux 为 `~/.ship-assistant/ship.db`），位于项目目录之外。
- 每日备份：同目录的 `backups` 文件夹，保留最近 7 份。
- 日志：`C:\Users\<用户>\.ship-assistant\server.log`。

## 测试

```
pytest tests
```

测试只使用临时文件和模拟的 GitLab、Jenkins，不访问真实服务，也不读写上面的数据库。

## 目录

| 路径 | 说明 |
|---|---|
| `app/` | 后端：接口、GitLab 与 Jenkins 调用、发布流程、Confluence 与 SQL 提取 |
| `static/` | 前端页面（单文件 Vue，无需构建） |
| `tests/` | 单元与流程测试 |
| `tools/` | 调试脚本和图标生成脚本 |
| `start.bat` / `start.sh` | Windows 和 macOS / Linux 的启动脚本 |
| `launcher.pyw` | 后台静默启动服务，等待就绪后打开页面 |
| `loading.html` | 启动时显示的加载页 |
| `make_shortcut.ps1` | 生成桌面快捷方式 |
