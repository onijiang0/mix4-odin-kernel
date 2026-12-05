# fts-backoff — FTS 触屏空 FIFO 中断风暴修复

小米 MIX 4（odin）FocalTech 触屏驱动在**亮屏、无手指触摸**时持续轮询空 FIFO，约 4600 次/秒，把一个核心吃满。

这个目录提供两套**互相独立**的实现，对应两种 root 体系。按你用的 root 选一个，不要同时装。

| 你的 root | 用哪个 | 方式 | 生效 |
|---|---|---|---|
| **APatch / KernelPatch** | [`kpm/`](kpm/) | 运行时 inline hook | 立即，可热卸载 |
| **KernelSU 系**（KernelSU / SukiSU / ReSukiSU） | [`ksu-module/`](ksu-module/) | 早期 init 绑定补丁驱动 | 需重启 |

> 为什么不能统一：`ksud` 没有 KPM 加载子命令（实测 `ksud 4.2.0-rc3`，`ksud kpm` 报 `unrecognized subcommand`）。KernelSU 系拿不到 KernelPatch 的运行时 hook 能力，只能在驱动加载前替换 `.ko`。

## 实测效果

Xiaomi MIX 4 / `5.10.302-qgki-odin-QiuChenly` / 驱动 `fts_touch_spi_k8.ko`：

| | 原始 | 修复后 |
|---|---|---|
| 触屏中断率（亮屏、无触摸） | 4815 次/秒 | **123 次/秒** |
| `irq/339-fts` CPU | 3240 ms / 5 s | **90 ms / 5 s** |

降幅约 97%。KPM 版本连续运行 9.8 小时、跨一次重启自动重载，无 `scheduling while atomic`、BUG、Oops、watchdog。

## 问题是什么

FTS 的线程化中断处理函数在亮屏空闲时持续读状态寄存器，读取本身"成功"但返回的事件数为 0。驱动认为有活干，低电平触发的中断线立刻又被拉低，形成空转。

## 修复思路

在状态读取之后统计连续空读次数，从第 4 次起在中断线程内 `msleep(1/2/4 ms)`，4 ms 封顶；读到真实事件或读取失败立即清零。

用线程内休眠而不是 `disable_irq` + `delayed_work`：FTS 是低电平触发配 `IRQF_ONESHOT`，中断线在 handler 执行期间已经被掩住，休眠不会积压 IRQ depth。受 `CONFIG_HZ=250` 和调度影响，实际睡眠与请求值不完全相等。

## 两套方案的取舍

| | KPM | KSU 模块 |
|---|---|---|
| 改 vendor `.ko` | 否 | 是（bind mount 补丁版） |
| 改 boot 分区 | 否 | 否 |
| 热加载 / 热卸载 | 是 | 否 |
| OTA 后 | 驱动变了主动拒绝加载 | 哈希不符直接失效 |
| 需要分发厂商二进制 | 否 | 否，用脚本自行生成 |
| 参数化 | 全部加载参数 | 固定绑定驱动哈希 |

如果设备能上 APatch，优先 KPM：改动面最小，出问题 `unload` 就还原。

## 改动边界

只处理触屏空 FIFO 这一条路径。没有碰调度、CPU 频率、电源管理、内存、中断触发类型、`IRQF` 标志，也没有改触摸上报路径。

KPM 版本还把作用域进一步收窄到中断线程——同一个状态读取函数也被 `pollForEvent`、`fts_ts_sleep_work`、probe 调用，那些调用者不受影响。

## 目录

```
kpm/                          APatch / KernelPatch
  fts_touch_backoff.c         源码（参数化，无硬编码）
  Makefile
  fts_touch_backoff.kpm       本机实测产物
  service.d/99-...sh          开机自启脚本
  README.md

ksu-module/                   KernelSU 系
  module.prop / service.sh / stage.sh
  early_guard.sh / rearm.sh / uninstall.sh / initrc/fts_guard.rc
  tools/make_patch_ko.py      从原始驱动生成补丁版（可复现）
  README.md
```

## 完整排查记录

[`CASE-STUDY.md`](CASE-STUDY.md) 记录了从现象到验证的全过程：怎么定位到中断线程、反汇编找到热路径、为什么选 inline hook 而不是 disable_irq、踩过的 9 个坑、以及 patch.ko 的逐字节复现过程。

如果只是想用，看各子目录的 README 就够；如果想知道为什么这么设计、或者要移植到别的机型，先读案例记录。

## 验证方法

```sh
# 中断计数：亮屏无触摸，应在 ~120/s 而不是 ~4600/s
awk '/fts$/{print $2}' /proc/interrupts

# KPM：看空读比例，真实触摸会让计数清零
kpatch su kpm ctl0 fts-touch-backoff s

# KSU：确认补丁驱动已挂载
sha256sum /vendor/lib/modules/fts_touch_spi_k8.ko   # 7ee7fad9...
grep cindy /proc/self/mountinfo
```

## 已知限制

- 空 FIFO 的**根本原因**（驱动 / 控制器 / 中断线）未查清，这里只抑制风暴，不是根治
- 真实手指的端到端延迟、多指并发、长时间偶发卡顿未量化
- 换 ROM 或换内核后必须重新核对目标函数与驱动哈希，不能直接套用
- KSU 方案强绑定驱动版本；KPM 方案靠入口特征校验兜底，不符就拒绝加载

## 许可

GPL-2.0-only
