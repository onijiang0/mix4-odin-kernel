# KSU 模块：FTS 空 FIFO 退避

适用于 **KernelSU 系**（KernelSU / SukiSU / ReSukiSU 等），走「早期 init 绑定已打过补丁的 vendor 驱动」这条路。

> 如果你的 root 是 **APatch / KernelPatch**，请用 [`../kpm/`](../kpm/) 的 KPM 版本。KPM 不改任何系统文件，还能热加载和秒级还原。

## 为什么 KSU 系必须用这个方案

`ksud` **没有 KPM 加载子命令**（实测 `ksud 4.2.0-rc3`，`ksud kpm` 直接报 `unrecognized subcommand`）。KernelSU 系没有 KernelPatch 的运行时 hook 能力，所以只能在驱动加载前把打过补丁的 `.ko` 换进去。

## 原理

SukiSU 支持在 `early-init` 阶段执行脚本。本模块用这个时机：

1. 校验 vendor 驱动的 SHA-256，必须是受支持的那一版
2. 把 `patch.ko` 通过 `mount -o bind` 覆盖到 `/vendor/lib/modules/fts_touch_spi_k8.ko`
3. 驱动随后由 vendor 正常加载，加载到的已经是补丁版

补丁内容：在 `fts_event_handler` 里那个 `0x87` 事件读取点后面插入空 FIFO 计数与退避，连续 4 次空读后 `msleep(1/2/4 ms)`，读到真实事件或出错立即清零。

### 一次性启动保护

```
arm 文件状态机：ARMED -> DISARMED
```

- `stage.sh` 只在下次开机准备输入，本身不挂载、不重启
- `early_guard.sh` 从 init 运行一次，**先把 arm 消耗成 DISARMED 再去挂载**
- 挂载失败就保持原厂驱动，不会留半残状态
- `service.sh` 在开机完成 + 稳定窗口后才重新 arm，供下一次开机使用

任何一步校验不通过（内核版本、驱动哈希、mountinfo 来源），都直接放弃，不影响触摸。

## patch.ko 自己生成，不用下载

仓库里**不包含** `patch.ko`。它是厂商驱动的衍生二进制，不适合以源码仓库分发，而且只对特定 ROM 的那一个驱动文件有效。

用 `tools/make_patch_ko.py` 从你设备上的原始驱动生成：

```sh
# 从设备取出原始驱动
adb pull /vendor/lib/modules/fts_touch_spi_k8.ko vendor.ko

# 生成补丁版
python3 tools/make_patch_ko.py vendor.ko patch.ko
```

脚本会：

- 校验输入 SHA-256 必须是 `1fbfa925380fdd310a3bd169fd4ab7a2c06652980a3ca5b232788f8c4dfa8c8b`
- 校验补丁位点仍是原厂指令（`cbnz w0, ...`），不是就中止
- 校验目标空白区仍是全零，避免覆盖活动代码
- 新增 3 条重定位：`adrp/add` 指向 `.bss` 计数器、`bl msleep`
- 把 `.rela.text` 整表搬到文件末尾（与原厂工具的布局一致）
- 写盘前自检补丁字节确实落位

在本机验证过：从原始 `vendor.ko` 生成的产物 SHA-256 为

```
7ee7fad9b34ea8d007987ebdd5e8f94594264e4296e3a6295f1647fe9d05ae2d
```

与参考实现逐字节一致。

## 安装

1. 生成 `patch.ko`，确认输出的 SHA-256 与上面一致
2. 把 `patch.ko` 放进模块目录
3. 打包成 zip 用 KernelSU/SukiSU 管理器安装，或直接放进 `/data/adb/modules/cindy_fts_guard/`
4. **重启**（这个方案必须在驱动加载前生效，不能热应用）

安装脚本（`stage.sh`）会核对驱动与补丁哈希后才 stage，任何不符直接退出。

## 撤销

```sh
touch /data/adb/modules/cindy_fts_guard/disable
```

然后重启。`uninstall.sh` 只清理本模块自己的私有路径，不动共享的 init 配置。

## 验证

```sh
# 中断计数（亮屏无触摸，应在 ~120/s 而不是 ~4600/s）
awk '/fts$/{print $2}' /proc/interrupts

# 确认补丁确实挂上了
sha256sum /vendor/lib/modules/fts_touch_spi_k8.ko   # 应为 7ee7fad9...
grep cindy /proc/self/mountinfo
```

## 限制

- 必须重启才生效，不能像 KPM 那样热加载/热卸载
- 强绑定内核版本与驱动哈希，OTA 后必须重新生成并核对
- 厂商驱动二进制被替换，虽然只改了 84 字节 + 3 条重定位，但终究是修改过的厂商代码
- 空 FIFO 的根本原因仍未查清，这里只是抑制风暴
