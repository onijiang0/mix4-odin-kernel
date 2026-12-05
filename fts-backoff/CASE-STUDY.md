# 案例记录：FTS 触屏空 FIFO 中断风暴

一份完整的排查记录，包含怎么发现问题、怎么定位、试过什么、什么没成功、最后怎么验证。

时间：2026-12-04 ~ 12-05
设备：Xiaomi MIX 4（odin），`OS4.0.8.0.XPBCNXM.3`

---

## 1. 现象

亮屏、手指不碰屏幕时，CPU 有核心长期高占用，息屏后恢复正常。

初看像是「某个线程在空转」，但单看占用率无法确定是哪个线程，也无法确定唯一原因。需要先定位到具体线程，再判断它在做什么。

---

## 2. 环境基线

先把事实固定下来，后面每一条结论都要能对回这张表：

| 项 | 值 |
|---|---|
| 机型 | MIX 4 / `odin` |
| ROM | `Xiaomi/odin/odin:17/CP2A.260605.016/OS4.0.8.0.XPBCNXM.3` |
| 内核 | `5.10.302-qgki-odin-QiuChenly` |
| 触屏驱动 | `fts_touch_spi_k8.ko` |
| 驱动 SHA-256 | `1fbfa925380fdd310a3bd169fd4ab7a2c06652980a3ca5b232788f8c4dfa8c8b` |
| 驱动大小 | 636440 字节 |
| 中断号 | 339（`msmgpio 23 Level fts`） |
| 输入设备 | `/dev/input/event4`，name = `fts` |
| root | APatch / FolkPatch（KernelPatch d09）+ SukiSU 并存 |

关键点：**中断是 Level 触发**，不是边沿。这决定了后面的方案选择。

---

## 3. 取证

### 3.1 先量中断率

不要凭感觉，直接数。

```sh
m(){ awk '/fts$/{print $2}' /proc/interrupts; }
A=$(m); sleep 3; B=$(m); echo "rate=$(( (B-A)/3 ))/s"
```

亮屏无触摸：

```
a=12490173 b=12503890 delta=13717 rate=4572/s
```

约 **4600~4800 次/秒**。息屏后立刻归零，唤醒后恢复。这一条就把范围缩到了「亮屏状态下的触屏中断」。

### 3.2 找中断线程的 CPU 开销

```sh
# 找 irq/339-fts 的 tid
for p in /proc/[0-9]*; do
  [ "$(cat $p/comm 2>/dev/null)" = "irq/339-fts" ] && echo ${p#/proc/}
done
# 得到 647，取 stime（单位 tick，100Hz）
awk '{print $15}' /proc/647/stat
```

对比挂载前后各 5 秒：

```
BASELINE: cpu_ticks=324  (= 3240 ms / 5s)
HOOKED:   cpu_ticks=15   (=  150 ms / 5s)
```

中断线程吃掉了 **65% 的单核**。

### 3.3 读内核符号

`/proc/kallsyms` 默认被 `kptr_restrict=2` 把地址清零了：

```
0000000000000000 t fts_event_handler  [fts_touch_spi]
```

改成 0 才能看到真实地址（root 可写）：

```sh
echo 0 > /proc/sys/kernel/kptr_restrict
cat /sys/module/fts_touch_spi/sections/.text    # 0xffffffe254901000
```

注意符号行格式是 `地址 类型 符号名\t[模块名]`，符号名后面跟的是 **Tab**，不是行尾。所以 `grep 'symbol$'` 匹配不到，必须用：

```sh
awk '$3=="fts_writeReadU8UX"{print $1}' /proc/kallsyms
```

这一点后面在开机脚本里又踩了一次。

### 3.4 反汇编定位

驱动模块带 `.symtab`（没 strip），直接能拿到函数边界。取 `.text` 段反汇编：

```sh
aarch64-linux-gnu-objdump -dr --no-show-raw-insn vendor.ko > v.dis
```

`fts_event_handler` 在 `0x1c708`。往里翻，找到读事件的调用：

```
1cc50:  mov  w8, #0x1
1cc54:  add  x3, sp, #0x40      ; buf
1cc58:  mov  w0, #0x87          ; cmd = 0x87
1cc5c:  mov  w1, wzr
1cc60:  mov  x2, xzr
1cc64:  mov  w4, #0x8           ; len = 8
1cc68:  mov  w5, #0x1
1cc6c:  strb w8, [x19, #681]
1cc70:  bl   fts_writeReadU8UX
1cc74:  ldrb w8, [sp, #71]      ; 读 buf[7]
1cc78:  mov  w2, w0
1cc7c:  and  x20, x8, #0x1f     ; 待处理事件数 = buf[7] & 0x1f
1cc80:  cbnz w0, 1ccac          ; 读失败 -> 错误路径
1cc84:  cbz  w20, 1ccac         ; 事件数 == 0 -> 直接跳过
```

**这段就是问题所在**：`0x1cc84` 那个 `cbz w20, 1ccac`。事件数为 0 时什么都不做，直接返回——但中断线是 Level 触发，一返回立刻又被拉低，于是无限空转。

### 3.5 确认这是唯一的热点

全模块搜 `0x87` 命令的调用点，只有 5 处：

| 地址 | 所在函数 | 是否热路径 |
|---|---|---|
| `0x1cc58` | `fts_event_handler` | **是**（中断线程） |
| `0x1cc90` | `fts_event_handler` | **是**（同一函数，读数据体） |
| `0x2ea8` | `pollForEvent` | 否（初始化/探测） |
| `0x1f360` | `fts_ts_sleep_work` | 否（休眠流程） |
| `0x1f398` | `fts_ts_sleep_work` | 否 |

只有 `fts_event_handler` 在中断线程里跑。**这直接决定了修复必须收窄作用域**——如果无脑给 `fts_writeReadU8UX` 全局加延迟，会把 probe 和休眠流程也拖慢。

---

## 4. 根因判断

能确认的：

- 亮屏空闲时中断以 ~4600/s 触发
- 中断线程每次读状态寄存器都「成功」，但事件数为 0
- 中断是 Level 触发，handler 一返回就重新触发

**不能确认的**：为什么 FIFO 会一直是空的、为什么中断线一直被拉低。可能是驱动状态机、控制器固件、或中断线电气问题。这个没有查清，方案设计上也**不依赖**这个结论——只处理「空读 → 立即重入」这个可观测的循环。

这个区分很重要：**抑制风暴 ≠ 根治原因**。文档里必须写清楚，不能让人误以为问题被解决了。

---

## 5. 一个关键发现：旧方案其实从未生效

设备上原本装着一个 KSU 模块 `cindy_fts_guard`，声明是「FTS Empty FIFO Backoff」，带一个 `patch.ko`（961544 字节，SHA-256 `7ee7fad9...`）。

检查它的运行状态：

```sh
cat /metadata/watchdog/ksu/cindy_fts_guard/arm
# ARMED

grep cindy /proc/self/mountinfo
# (空)

sha256sum /vendor/lib/modules/fts_touch_spi_k8.ko
# 1fbfa925...   <- 还是原版
```

**`arm` 是 ARMED，但 bind mount 不存在，vendor 驱动哈希也是原版。**

也就是说：这个模块的 `early_guard.sh` 应该在 `early-init` 阶段把补丁版挂上去，但实际没挂成功（或者挂载时机晚于驱动加载）。驱动加载到的始终是原版。

这解释了为什么中断风暴一直存在——**从来没有生效过**。

顺带说明：这个模块依赖 SukiSU 的早期 init 执行脚本，而本机 root 实际是 APatch/FolkPatch。启动顺序对不上，挂载自然没发生。

---

## 6. 方案设计

### 6.1 为什么不用「改驱动文件」

已经试过（就是上面那个 `patch.ko`）。问题：

- 要 bind mount 到 `/vendor/lib/modules/`，依赖 root 方案的早期 init 能力
- 强绑定驱动 SHA-256，OTA 就失效
- 要分发修改过的厂商二进制

### 6.2 为什么选 inline hook

本机 root 是 APatch（KernelPatch d09），提供运行时 KPM 加载能力：

```sh
kpatch su kpm load xxx.kpm
```

优势：不碰任何系统文件、立即生效、`unload` 秒级还原、OTA 无影响。

代价：只对 KernelPatch 系可用。KernelSU 系（`ksud 4.2.0-rc3`）**没有 kpm 子命令**，只能走 bind mount 那条老路。这就是仓库里要维护两套方案的原因。

### 6.3 为什么是线程内休眠，不是 disable_irq

另一种常见做法是 `disable_irq()` + `delayed_work` 延迟重新启用。这里不用，原因：

- 中断是 **Level 触发 + `IRQF_ONESHOT`**，handler 执行期间中断线本来就是被掩住的
- 在线程化 handler 里 `msleep` 不会积压 IRQ depth，也不会丢中断
- `disable_irq` 会改动 `irq_desc` 的 depth 计数，异常路径下容易泄漏，导致中断永久关闭

用休眠的副作用是时间不精确（`CONFIG_HZ=250`，调度粒度 4ms 起），但这里本来就是毫秒级退避，精度无关紧要。

### 6.4 退避曲线

```
连续空读次数:  1  2  3  4  5  6  7+ (封顶)
睡眠(ms):      0  0  0  1  2  4  4
```

- 前 3 次不睡：留出真实触摸的响应余量
- 从第 4 次开始 1/2/4ms 递增，4ms 封顶：避免长延迟影响触摸手感
- **读到真实事件或读失败立即清零**：保证触摸响应不被历史状态拖累

### 6.5 作用域收窄

只在 `comm` 满足 `irq/*fts*` 的线程里生效：

```c
static int in_target_irq_thread(void)
{
    const char *comm = get_task_comm(current);
    if (!comm) return 0;
    if (!starts_with(comm, "irq/")) return 0;
    return contains(comm, "fts", 15);
}
```

这样 `pollForEvent`、`fts_ts_sleep_work`、probe 里的同一函数调用完全不受影响。这一点比旧的二进制补丁更精确——旧补丁改的是函数体内部，没有线程维度。

---

## 7. 实现要点

### 7.1 目标函数入口校验

加载前必须确认 hook 的是对的函数。最初的实现只查第一条指令：

```c
#define PROLOGUE_SCS 0xf800865eu   /* str x30, [x18], #8 */
```

**这里犯了个错**：实测发现 `fts_input_report_key` 的第一条指令**恰好也是** `0xf800865e`（arm64 开了影子调用栈后，几乎所有非叶函数都是这个入口）。只查一条根本挡不住。

加第二条：

```c
#define FTS_SECOND_INSN 0xd101c3ffu   /* sub sp, sp, #0x70 */
```

验证效果：

```
非目标函数 + strict=1:
  [-] KP E fts-touch-backoff: second insn a9be7bfd at ffffffd904eb1edc
      does not match the FTS status-read body, refusing
```

正确拒绝。

### 7.2 msleep 的解析

`msleep` 既不在 KPM 的符号表里，内核也没 `EXPORT_SYMBOL`。KPM 加载时会报：

```
[-] KP E unknown symbol: msleep
```

解法：通过 `kallsyms` 运行时解析（内核开了 `CONFIG_KALLSYMS_ALL`）：

```c
static void (*msleep_fn)(unsigned int);
msleep_fn = (void *)resolve("msleep");
```

`resolve` 先试 `kallsyms_lookup_name`，失败再走 `kallsyms_on_each_symbol` 遍历。

### 7.3 模块符号名的坑

模块内符号在 kallsyms 里带编译器后缀，例如：

```
ffffffe25491d708 t fts_event_handler.5d025dd43021532682aefcd96c57e0f2  [fts_touch_spi]
ffffffe254902038 t fts_event_handler.5d025dd43021532682aefcd96c57e0f2.cfi_jt  [fts_touch_spi]
```

所以精确匹配要用 `kallsyms_on_each_symbol` 自己比对字符串，不能指望 `kallsyms_lookup_name("fts_writeReadU8UX")` 直接命中。

---

## 8. 验证

### 8.1 中断率

| 状态 | 中断率 | irq/339-fts CPU |
|---|---|---|
| 挂载前 | 4815 /s | 3240 ms / 5s |
| 挂载后 | **123 /s** | **90 ms / 5s** |
| 卸载后 | 4618 /s | — |

降幅约 97%。

### 8.2 触摸路径没被误伤

`ctl0` 的统计：

```
reads=57031 empty=56642 delays=55847 slept_ms=222570
```

`empty/reads` ≈ 99%，说明有 1% 的读是**非空**的——那些是真实触摸事件，被正确识别、计数正常清零。如果比例是 100%，反而说明可能把触摸也当空读了，那才是危险的。

### 8.3 跨重启

重启后内核地址因 KASLR 变化：

```
重启前  target=ffffffe2549088e8
重启后  target=ffffffd904e9f8e8
```

模块按符号名解析，自动跟上，正常挂载。开机日志：

```
12-04 23:13:28 loaded ok
```

开机约 63 秒后自启成功。

### 8.4 长稳

连续运行 9.8 小时（uptime 35417s），全程检查：

```sh
dmesg | grep -iE "scheduling while atomic|BUG:|Oops|nobody cared|WARNING:|watchdog"
```

无命中。

> 排查时看到一条 `Call trace`，追进去是 `kswapd0` 在 `qrtr_endpoint_post` 里 GFP_ATOMIC 分配失败，属于高通 SMD/GLINK IPC 在内存压力下的问题，栈里没有 FTS 或 hook 帧，与本改动无关。**不能看到 Call trace 就归因给自己的改动**，要读栈。

---

## 9. 踩过的坑汇总

| 坑 | 表现 | 解法 |
|---|---|---|
| kallsyms 符号名带 Tab | `grep 'symbol$'` 永不命中，开机脚本死等 120s | `awk '$3=="name"'` |
| shell 函数名 `log` | 与系统 `log` 命令递归，脚本卡死 | 改名 `kp_log` |
| `kptr_restrict=2` | 所有符号地址显示 0 | `echo 0 > /proc/sys/kernel/kptr_restrict` |
| 入口只校验一条指令 | `fts_input_report_key` 首指令相同，会 hook 错 | 加第二条指令校验 |
| KPM 符号表没有 msleep | 加载报 `unknown symbol: msleep` | 运行时 kallsyms 解析 |
| kpatch 在 app 目录 | app 更新后路径变，自启脚本失效 | 拷到 `/data/adb/kpm/` |
| `.rela.text` 的 `sh_entsize` 是 8 | 按 8 字节解析，条目全错位 | 按 `sh_size / 24` 算条目数 |
| 补丁位点无现成重定位 | 直接改字节，`bl msleep` 跳到错误地址 | 新增 3 条 RELA 条目 |
| KPM 无开机自加载 | 重启后模块消失 | APatch `service.d/` 脚本触发 |

---

## 10. 复现 patch.ko 的过程（KSU 方案）

KSU 系只能用 bind mount 补丁驱动，但仓库不能分发厂商二进制。于是写了 `make_patch_ko.py` 从原始驱动生成。

过程中搞清了补丁的全部改动：

**A. 补丁位点** `.text+0x1cc80`，原指令 `cbnz w0, 1ccac`（读失败跳错误路径），改为 `b 0x500`。

**B. 新增 84 字节例程**放在 `.text+0x500`（原厂这里是全零空白）：

```
adrp x9, <counter>        ; 需要重定位
add  x9, x9, :lo12:<counter>
cbnz w0,  reset           ; 读失败
cbnz w20, reset           ; 有事件
ldrb w10, [sp,#64]        ; buf[0]
cbnz w10, reset           ; 首事件非 0
ldr  w10, [x9]            ; streak
cmp  w10, #6
cinc w10, w10, cc         ; ++streak，封顶 6
str  w10, [x9]
cmp  w10, #4
b.cc no_sleep             ; 未到阈值
sub  w0, w10, #4
mov  w10, #1
lsl  w0, w10, w0          ; 1 << (streak-4)
bl   msleep               ; 需要重定位
mov  w2, #0
b    ok
reset:
str  wzr, [x9]
cbnz w0, fail
b    ok
```

**C. 三条重定位**（原文件都没有，必须新增）：

| 偏移 | 类型 | 目标 |
|---|---|---|
| `0x500` | `R_AARCH64_ADR_PREL_PG_HI21` | `.bss + 5584`（计数器） |
| `0x504` | `R_AARCH64_ADD_ABS_LO12_NC` | 同上 |
| `0x53c` | `R_AARCH64_CALL26` | `msleep` |

**D. `.bss` 扩 4 字节**给计数器腾位置（5584 → 5588）。

**E. `.rela.text` 整表搬到文件末尾**。原表在 `0x3b9d8`，后面还跟着别的节，原地追加会覆盖。搬到末尾后，原处 325032 字节变成死数据，节头指向新位置。模块加载器只认节头，旧副本无害。

最终验证：

```
输入  1fbfa925...  (636440 B)
输出  7ee7fad9...  (961544 B)
```

**与参考实现逐字节一致。** 这说明对补丁的理解是完整的，不是「能跑就行」。

---

## 11. 没解决的部分

诚实地列出来：

1. **空 FIFO 的根本原因未查清**。可能是驱动状态机、控制器固件、或中断线电气问题。当前方案只抑制了「空读 → 立即重入」这个循环，没有消除空读本身。
2. **真实手指的端到端延迟未量化**。`adb input swipe` 只能证明系统注入不受影响，不能替代物理触控测试。多指并发、快速连击、长按拖拽都没测。
3. **SystemUI 卡顿场景未复现验证**。降低中断率应该能缓解，但没做帧耗时对比。
4. **KSU 方案的完整链路未在本机验证**。本机是 APatch 环境，`ksud` 不生效，KSU 模块只能在实际 KSU 设备上验证。`make_patch_ko.py` 的字节级复现已验证，但 bind mount 时机、early-init 执行顺序依赖 SukiSU 的具体实现。
5. **OTA 后需要重新核对**。驱动一变，两套方案的校验都会拒绝加载——这是有意设计，不是缺陷，但需要人工跟进。

---

## 12. 改动边界

只碰触屏空 FIFO 这一条路径。

**没改**：调度器、CPU 频率、电源管理、内存、中断触发类型、`IRQF` 标志、触摸上报路径（`fts_enter_pointer_event_handler` / `fts_leave_pointer_event_handler` / `fts_input_report_key` 全部原样）。

**KPM 方案的实际改动**：`fts_writeReadU8UX` 函数入口前 4 条指令被替换为跳转，跳板执行完原指令后跳回。其余代码零改动。

**KSU 方案的实际改动**：驱动 `.text` 里 84 字节 + 1 条跳转指令 + 3 条重定位 + `.bss` 扩 4 字节。

两者都远小于「重写驱动」或「改内核调度」的改动量。
