# CelSector × XToys 桥接脚本

把 CelSector v1.2.1 的游戏状态（射击、刺激度、生命值下降）映射到 XToys。当前版本 **v17.2**。

## 文件分工

| 文件                       | 作用                                                                                |
| ------------------------ | --------------------------------------------------------------------------------- |
| `xtoys_bridge.py`        | 主控。启动时定位组件，之后每 30ms 读一次数值、写进共享格子 `CelSector.exe + 0x19E00`，并负责失效检测、重定位、控制台界面和断线重连 |
| `ndscan.py`              | 底座。打开游戏进程、枚举可读内存区域、按 16MB 分块读取，对上层提供统一的 `P` 对象                                    |
| `locate.py`              | 按类名定位实例。走「名字字符串 → klass → vtable → 实例」三级跳，返回所有匹配组件                                |
| `chainfind.py`           | 反向指针链搜索。从某个字段地址逐层反推父指针，每跳都用类名校验；同时提供模块地址范围枚举                                      |
| `启动桥接.bat`               | 双击入口。先检查上面 4 个 py 是否齐全，再挑一个可用的 Python 启动                                          |
| `CelSector脚本-v17.2.json` | XToys 侧脚本。导入后读共享格子，按规则触发设备输出（volume / pattern / frequency）                        |
| `requirements.txt`       | Python 依赖清单。只有一行 `numpy`，供 `pip install -r` 使用                                     |
| `_runtime/`              | **只在一键包里**：内置 Python 3.12.10 + numpy 2.5.5，双击即用。源码包里没有这个文件夹                    |

依赖是单向的：`ndscan` 是底座，`locate` 和 `chainfind` 依赖它，`xtoys_bridge` 依赖前三者。**四个 py 加 bat 必须成套使用，缺任意一个，bat 会直接报错退出。**

## 环境相关

### 操作系统

- 仅支持 **Windows 64 位**。
- 脚本用到 `msvcrt`（控制台按键）和 `ctypes.wintypes`（Windows API）。

### Python 与依赖

- 建议 **Python 3.10 及以上，64 位**。实测环境为 Python 3.13。
- 唯一第三方依赖是 **numpy**。其余模块均为标准库（`ctypes`、`msvcrt`、`struct`、`threading` 等）。
- **源码包不含运行时**：`启动桥接.bat` 会先找同目录的 `_runtime`，没有才去系统里找一个能用的解释器。所以手动部署和改造前一样——目标机没装 Python、或装了但缺 numpy，双击后会在控制台报错退出。**一键包**已带 `_runtime`，不需要这一段，跳到「使用步骤」即可。
- 安装 Python 时建议勾选 "Add Python to PATH"；即使没勾选，安装器附带的 **py launcher**（`py.exe`）通常也能被 bat 识别。

### 安装步骤（首次使用）

也可以直接下载 Release 里的[一键整合包](https://github.com/midto233/celsector-xtoys-bridge/releases/latest/download/CelSector-XToys-Bridge-v17.2-%E4%B8%80%E9%94%AE%E6%95%B4%E5%90%88%E5%8C%85.zip)。

1. 安装 Python 3.10+ 64 位，安装时勾选加入 PATH。
2. 在本目录打开命令行，安装唯一依赖：
   ```
   python -m pip install -r requirements.txt
   ```
3. 验证依赖是否就绪：
   ```
   python -c "import numpy; print(numpy.__version__)"
   ```
   能打印出版本号即成功。

### 常见安装问题

- **双击 bat 提示 `Python not found`**：Python 未安装、未加入 PATH，且系统里没有 `py.exe`。重装 Python 并勾选 PATH，或手动把安装目录加入环境变量。
- **`import numpy` 报错**：依赖没装，或装到了另一个 Python 环境。确认命令行里的 `python` 与 bat 启动的是同一个解释器。
- **控制台中文乱码**：bat 已设置 `PYTHONUTF8=1` 和 UTF-8 代码页；仍有问题时改用 Windows Terminal 或更换控制台字体。

## 使用步骤

1. **启动游戏**：打开 `CelSector.exe`，进到能开枪的界面。停在主菜单或存档选择界面时，组件还没建立，扫描会失败。
2. **双击 `启动桥接.bat`**：控制台显示 `[可用]` 即表示桥接就绪，数值开始上报。

运行中可按 `U` 强制重扫全部组件（需稳定上报 3 秒以上才生效）。出错时会弹单键菜单：`R` 重试，`Q` 退出。

## 运行期常见问题

- **提示 `OpenProcess failed err=5`**：权限不足。右键 bat，选择"以管理员身份运行"。
- **组件未定位 / 读数是 `--`**：多半是还停在菜单或加载画面。进入有实际玩法的界面后按 `U` 强制重扫。
- **开枪没有输出**：先看控制台有没有报"弹药锚点没定位到"。切枪那一两秒读不到武器链属于正常，会自动重找。
- **读档后数值不动**：组件实例换地址了，脚本会自动重定位；控制台会打印"正在重定位"，等它完成或按 `U`。

## 免责声明

1. 全程ai制作，作者未看过代码；仅供个人学习、研究，不得用于商业用途与任何性质的牟利
2. 内存读取行为可能涉及游戏或平台，可能被视为违反服务条款，使用前请自行确认并承担后果
3. 输出强度、设备使用时间长请自行控制，注意安全，避免产生任何后果自负
4. 仅以读取方式访问本机游戏进程内存，不注入DLL，不修改游戏数据
