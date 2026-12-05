# KPM 模块：FTS 空 FIFO 退避

适用于 **APatch / KernelPatch** 系，用运行时 inline hook，不改任何系统文件。

> 如果你的 root 是 **KernelSU 系**（KernelSU / SukiSU / ReSukiSU），请用 [`../ksu-module/`](../ksu-module/)。`ksud` 没有 KPM 加载能力，只能走绑定补丁驱动的路。

## 为什么这个方案更干净

| | KPM | KSU 模块 |
|---|---|---|
| 改 vendor `.ko` | 否 | 是（bind mount 补丁版） |
| 改 boot 分区 | 否 | 否 |
| 生效方式 | 立即 | 需重启 |
| 撤销 | `kpm unload`，秒级 | 移除模块 + 重启 |
| OTA 后 | 驱动变了会拒绝加载 | 哈希不符直接失效 |
| 分发厂商二进制 | 否 | 需自行生成 |

## 通用化设计

所有设备相关参数都是加载参数，源码里没有硬编码：

```sh
kpatch su kpm load fts_touch_backoff.kpm "symbol=fts_writeReadU8UX cmd=0x87 len=8"
```

| 参数 | 默认 | 说明 |
|---|---|---|
| `symbol` | `fts_writeReadU8UX` | 要 hook 的状态读取函数 |
| `cmd` | `0x87` | 读事件用的命令字节 |
| `len` | `8` | 状态缓冲长度 |
| `streak` | `4` | 连续空读多少次后开始睡 |
| `streakmax` | `6` | 计数上限 |
| `maxms` | `4` | 单次睡眠封顶（ms） |
| `thread` | `fts` | IRQ 线程 comm 里要匹配的子串 |
| `strict` | `1` | 校验目标函数入口特征 |
| `autoprobe` | `0` | 找不到时是否尝试备选符号名 |

## 安全校验

加载前会核对目标函数的**前两条指令**：

- 第 1 条必须是 `0xf800865e`（`str x30, [x18], #8`，arm64 影子调用栈入口）
- 第 2 条必须是 `0xd101c3ff`（`sub sp, sp, #0x70`）

只查第一条是不够的——实测 `fts_input_report_key` 的第一条指令**恰好相同**，但函数体完全不同。加上第二条才能区分，否则会 hook 错函数。校验失败就拒绝加载，不会盲目 patch。

不确定目标函数时用 `strict=0` 只做地址合法性检查，但那只适合你自己已经反汇编确认过的场景。

## 作用域收窄

同一个 `fts_writeReadU8UX` 也被 `pollForEvent`、`fts_ts_sleep_work`、probe 调用。模块通过 `comm` 前缀 `irq/` 加 `fts` 子串，**只对中断线程退避**，其它调用者完全不受影响。

## 编译

需要一个 KernelPatch 源码树提供头文件：

```sh
make TARGET_COMPILE=aarch64-linux-gnu- KP_DIR=/path/to/KernelPatch
```

产出 `fts_touch_backoff.kpm`。仓库里附带的本机实测产物：

```
sha256 032105781cf17539cf379b4c8dad1b759e4e4c1d8f4be5354886eb530a239d7d
```

## 部署

```sh
K=/data/adb/kpm/kpatch
$K su kpm load fts_touch_backoff.kpm
$K su kpm ctl0 fts-touch-backoff s     # 统计
$K su kpm unload fts-touch-backoff     # 还原
```

`ctl0` 输出示例：

```
symbol=fts_writeReadU8UX target=ffffffd904e9f8e8 hooked=1 cmd=87 len=8
streak=6/6 maxms=4 reads=3365 empty=2976 delays=2181 slept_ms=7906
```

`empty/reads` 低于 100% 说明真实触摸被正确识别、计数有清零。

## 开机自启

KernelPatch 本身**没有**开机自动加载 KPM 的机制（源码里 `kp_notify_modules_event` 连调用者都没有），必须外部触发。

`service.d/99-fts-touch-backoff.sh` 由 APatch 以 root 执行：

1. `disable` 标记存在 → 跳过
2. 等 `sys.boot_completed=1`（最多 240 s）
3. 等 `fts_writeReadU8UX` 出现在 `/proc/kallsyms`（最多 120 s），驱动没加载就放弃
4. 已加载则跳过（幂等，兼容软重启）
5. 加载后回读 `kpm list` 确认

注意两点实现细节：

- `kpatch` 要从 app 目录**拷出来**，app 更新会换掉 `/data/app/~~xxx==/` 路径
- 脚本里不能用 `log` 作为函数名，会与系统 `log` 命令递归死循环

## 实测

Xiaomi MIX 4 / 5.10.302-qgki-odin-QiuChenly：

| | 原始 | KPM 生效 |
|---|---|---|
| 中断率 | 4815/s | **123/s** |
| irq/339-fts CPU | 3240 ms / 5 s | **90 ms / 5 s** |

连续运行 9.8 小时、跨一次重启自动重载，无 `scheduling while atomic`、BUG、Oops、watchdog。重启后内核地址因 KASLR 变化（`ffffffe2…` → `ffffffd9…`），模块按符号名解析仍正常挂载。

## 限制

- 只在 APatch / KernelPatch 上有意义
- 真实手指的端到端延迟、多指并发、长时间偶发卡顿未量化
- 空 FIFO 的根本原因仍未查清，这里只抑制风暴
- 换 ROM / 换内核后必须重新核对目标函数，不能直接套用
