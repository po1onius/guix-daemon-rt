# guix-daemon-rt

用 Rattle 实现的独立 Guix 构建守护进程。服务端、存储、构建调度、垃圾回收、NAR 和系统工具层都在 [src](src/) 中，提供 worker 协议 1.100，使用 [SQLite 模式 7](schema.sql)。构建时无需 Guix 源码树，也不链接原来的 C++ daemon、libstore 或 libutil。

目标平台为原生 **x86-64-v3 Linux**。程序名仍为 `guix-daemon`。运行时使用 Guix 客户端提供的 `authenticate`、`substitute`、`perform-download`、`offload`、`discover` 和 `gc --list-busy` 命令。

> [Rattle 上游](https://github.com/anthropics/rattle) 将此工具链标为未经安全审计的研究预览。请在隔离环境评估。处理器需要满足 x86-64-v3 的全部要求，程序不会在启动时逐项检查。

## 快速构建

在安装 Guix 的主机上克隆本仓库。标准库和证明产物需要约 10 GiB 临时空间，初次自举工具链还需额外资源。

```sh
git clone https://github.com/po1onius/guix-daemon-rt.git
cd guix-daemon-rt
out=$(guix time-machine -C channels.scm -- build -f guix.scm)
"$out/bin/guix-daemon" --version
cat "$out/share/guix/guix-daemon.axioms"
```

[channels.scm](channels.scm) 固定了验证所用的 Guix 及扩展频道版本。编译器来自 [chorong](https://github.com/po1onius/cchanl)，其频道没有 Guix 认证引介。使用前请自行核对所固定的提交。构建还会核对 Rattle 3237c14 源码包的 SHA256。使用 time-machine 无需替换系统频道。

如果当前频道已提供 `rattle@0.0-0.3237c14`，可直接运行以下命令。构建通过 `verify.sh` 验证标准库和 daemon，并在安装到 store 后使用独立的临时存储运行测试。保留第一次的输出，再运行第二条命令可以复核可复现性。

```sh
out=$(guix build -f guix.scm)
guix build --check -f guix.scm
```

[guix.scm](guix.scm) 提供 `guix-daemon-rattle` 包，包含 SQLite、libgcrypt、zlib、libbz2、slirp4netns 和 libnftables 等依赖。当前工具链生成的 ELF 不能执行 `strip`，包定义已关闭该步骤。

### 用 rattle-bin 本地验证

当前频道提供 `rattle-bin@2026.12.22` 时，可以直接使用它提供的预编译 `rattle` 命令。此路径需要信任该二进制。验证脚本仍从固定的完整源码归档检查逻辑、Linux 模型和标准库。首次运行 `library` 后，修改 daemon 只需重跑 `check` 或 `release`。

```sh
export RATTLE_SOURCE="$(guix build --source rattle@0.0-0.3237c14)"
export RATTLE_BUILD="$PWD/rattle-build/total"
guix shell rattle-bin -- bash verify.sh library
guix shell rattle-bin -- bash verify.sh check
```

`check` 检查全局 `#![total]` 和 `#![never_panics]` 标记、daemon 定理、MIR 类型和静态初始化。`release` 包含这些检查，还会链接 C 库、执行最终的 `verdict` 并核对外部符号及每个符号的无 panic 假设。

```sh
export GUIX_BIN="$(dirname "$(command -v guix)")"
guix shell rattle-bin gcc-toolchain libgcrypt libgpg-error sqlite zlib bzip2 nftables slirp4netns -- \
  bash -c 'export CPPFLAGS="-DHAVE_BZLIB_H -DHAVE_LIBNFTABLES" LIBS="-lsqlite3 -lgcrypt -lz -lbz2 -lnftables"
           export SLIRP4NETNS="$(command -v slirp4netns)"
           bash verify.sh release'
python3 -B tests.py "$RATTLE_BUILD/guix-daemon"
```

## 试运行

先在临时目录里启动，使用另一终端连接打印出的套接字。以下示例禁用替代源和远程构建。结束时用 Ctrl-C 停止测试进程，再清理这个临时目录。

```sh
root=$(mktemp -d)
export NIX_STORE_DIR="$root/store" GUIX_STATE_DIRECTORY="$root/state"
export GUIX_DATABASE_DIRECTORY="$root/db" GUIX_LOG_DIRECTORY="$root/log"
export GUIX_CONFIGURATION_DIRECTORY="$root/etc" GUIX_DAEMON_SOCKET="$root/socket"
export GUIX=$(command -v guix)
mkdir -p "$NIX_STORE_DIR" "$GUIX_CONFIGURATION_DIRECTORY"
printf '%s\n' "$GUIX_DAEMON_SOCKET"
"$out/bin/guix-daemon" --listen="$GUIX_DAEMON_SOCKET" --no-substitutes --no-offload --debug
```

客户端也要指向同一个 store。可将以下命令的首行替换为刚才的实际目录。

```sh
root=/tmp/replace-with-test-directory
NIX_STORE_DIR="$root/store" GUIX_DAEMON_SOCKET="$root/socket" guix build hello -d
```

系统部署前应在隔离环境中复核 FFI 和权限边界，备份 store、状态目录、数据库以及签名配置。保持两版的 store 前缀、状态路径、构建用户组和权限模式一致。等当前构建结束，停止旧进程后再切换同一路径的可执行文件和服务。出现问题时停止新版并切回旧版。两个程序使用相同的模式 7，无需格式迁移。发布已有路径时用 `renameat2(RENAME_EXCHANGE)` 保留旧内容到数据库提交，登记失败会回滚。文件系统交换和 SQLite 提交之间仍存在断电窗口。

## Guix System 集成

[guix-with-rattle.scm](guix-with-rattle.scm) 提供一个组合包，将标准 `guix` 包的客户端和支持文件与本项目的 daemon、外部假设清单合并。它使用现有的 `guix-configuration` 接口，无需修改 Guix。以下示例假定当前频道提供上述 Rattle 版本，配置使用标准 Guix 客户端。按实际检出位置修改路径。

```scheme
(use-modules (gnu))
(use-service-modules base)

(define guix-with-rattle
  (primitive-load "/absolute/path/to/guix-daemon-rt/guix-with-rattle.scm"))

(modify-services %base-services
  (guix-service-type config =>
    (guix-configuration
      (inherit config)
      (guix guix-with-rattle))))
```

将 `modify-services` 表达式用于操作系统配置的 `services` 字段。它保留既有的 `privileged?` 设置。如果原系统使用定制的 Guix 客户端，先核对组合包中的客户端选择。移除上述覆盖即可恢复服务的默认包。

固定输出沙箱默认允许使用宿主回环接口。为兼容会丢弃回环地址数据包的 libslirp，daemon 在构建器私有网络命名空间内将目的地址 `127.0.0.1` 转到 slirp 网关。此功能需要内核支持 `nf_tables`、`nft_chain_nat` 和 `nft_nat`。缺少 libnftables 或内核支持时，主机名仍由沙箱内的 `/etc/hosts` 映射，直接访问 `127.0.0.1` 的结果取决于 libslirp，`--debug` 会输出诊断。指定 `--isolate-host-loopback` 后，构建器使用自己的回环接口，禁止通过网关访问宿主回环。

## 实现与证明范围

- `wire.rt` 负责字节流，`protocol.rt` 定义请求和响应。可恢复的业务错误在完整读取请求后返回。帧截断和非法填充会终止当前会话。
- `net.rt` 接管客户端套接字。会话的读写缓冲区共享同一个描述符，最后一个持有者释放时关闭连接。读写契约保证成功返回的字节数不超过缓冲区长度。
- 本地会话子进程将客户端 PID 写入 `/proc/PID/cmdline` 显示的第二个参数，供 `guix processes` 识别。原参数过短时会尝试将首个参数缩短为 `guix-daemon`，若空间仍不足则保留原参数并输出调试日志。主进程的参数不变。
- `nar.rt` 用显式栈处理目录和字节文件名，在同一遍流中生成归档摘要、内容摘要并查找引用。大文件和大文本按 64 KiB 分块读写。引用扫描保留块尾 31 字节，根据候选标识的相邻字节计算步长，命中时比较完整标识。
- `store.rt`、`db.rt` 和 `files.rt` 管理暂存、输出锁和批量登记。多输出之间允许自引用，拒绝跨输出环。顶层普通文件去重时复用当前操作已计算的 NAR 摘要，遇到损坏的缓存链接时原子替换该链接。
- `gc.rt` 使用 SQLite 递归查询标记可达路径，每批读取至多 256 个候选项，并先删除引用它们的死路径。登记事务持有共享 GC 锁，回收在独占锁内记录存储项编号上界，分批查询时排除随后登记的新项。全量回收在锁外清理已移走的目录。限量回收分开统计已释放的磁盘块和可能由去重索引持有的块，后者只有在最后的缓存链接成功删除后才计入已释放空间。
- `plan.rt` 对派生图去重并调度依赖，`build.rt` 管理任务、构建轮次、检查和修复。`--keep-going` 下，准备和运行阶段的错误只阻止依赖相应目标的任务，超时优先于永久失败。本地并发额度独立于远程构建。Linux 隔离使用命名空间、只读输入挂载及独立构建身份。固定输出沙箱通过 slirp4netns 和 TUN 联网，缺失时保持网络隔离。内置下载按 Guix 的约定在沙箱外调用 `guix perform-download`。
- `substitute.rt` 按依赖层批量查询替代源，在取得各输出锁后并发下载已就绪的项。`--max-jobs=0` 仍保留一个下载位置。若目标可下载但替代源缺少依赖，构建输入完成后只重试一次。
- `verify.sh` 先检查 Rattle 逻辑和 Linux 模型，再使用上游各标准库的筛选规则生成分片定理。上游部分标准库模块有未完成的证明，最终验证要求实际使用的代码具备所需证明。daemon 自身没有跳过的模块，也没有使用跳过证明的构建模式。
- [src/main.rt](src/main.rt) 同时启用 `#![total]` 和 `#![never_panics]`。所有 daemon 的 Rattle 函数都要求无 panic，默认还要求终止。命令行和派生解析、路径编码、引用扫描、摘要重写、构建队列和多输出环检测均按 `total` 验证。[specs/](specs/) 和 [proofs/](proofs/) 中的 AnTT 定义还约束存储名称、归档目录项、填充长度和权限判定等性质。
- [循环证明](proofs/Invariants.antt) 使用剩余输入长度、待处理位数或待处理目标数作为递减量。多输出环检测使用 `待访问输出数 × 2^64 + 栈长`。每次展开输出都会将它从待访问表删除，[删除引理](proofs/Lib.antt) 保证表长减少。栈长始终小于 `2^64`，因此即使压入新的引用，递减量也会变小。其余迭代只会缩短栈。
- 常驻监听、阻塞 I/O、进程控制、未承诺返回的外部调用，以及依赖它们的调用者和析构函数显式标为 `#[partial]`，只取消终止要求。`#[unconfined]` 允许执行 I/O 或退出。读取时钟或写入命令行输出失败时返回错误，写入标准错误流的诊断失败时继续处理。证明没有覆盖资源耗尽、整个协议的行为等价性、系统调用的效果或崩溃恢复。
- `src/ffi.rt` 集中声明外部调用。`ffi/` 负责 C ABI、系统调用、SQLite、libgcrypt 和压缩库适配。全局契约不会自动约束外部声明，每个 C 符号都显式声明 `#[never_panics]`。这些声明是构建逐项核对的外部假设，C 实现未经 Rattle 证明。最终结论针对 MIR，依赖 `.axioms` 中的契约、编译后端、链接过程、libc 和外部库。该工具链仍处于研究预览阶段。

## 测试与基准

Make 目标使用当前频道。也可以在下列 `make` 命令后追加 `GUIX_BUILD='guix time-machine -C channels.scm -- build'` 来指定用于构建的 Guix。测试需要 Python 3、SQLite 支持和可用的 Guix 客户端。互操作测试和基准默认从 PATH 查找同协议版本的 C++ `guix-daemon`，可用 `REFERENCE=/path/to/guix-daemon` 指定。

```sh
make check
make check-interop
make benchmark MIB=64
make check-offload
make check-system
```

- `make check` 对安装后的 daemon 执行独立测试，检查协议、数据库、归档、构建、GC、并发和失败恢复。
- `make check-interop` 检查新旧实现共享存储、双向签名传输、服务切换、进程可见性、替代源、远程构建和并发 GC。测试期间在临时目录生成签名密钥。临时目录有至少 5 GiB 可用空间时，运行 `RATTLE_TEST_LARGE=yes make check-interop` 可额外上传 4 GiB 加 7 字节并核对归档摘要、存储地址、SQLite 长度和 GC 释放量。
- `make benchmark` 交替运行两种实现，分别测量开启和关闭去重时的平面及递归上传。报告 5 次耗时和会话峰值内存的中位数。内容、地址、摘要、权限和硬链接检查均在计时之外。
- `make check-offload` 需要 OpenSSH、Guile-SSH、iproute2 和 util-linux。它使用私有网络、临时密钥和两座独立存储，验证真实 SSH 远程构建。
- `make check-system` 通过 [system-tests.scm](system-tests.scm) 构建两份 Guix System 磁盘镜像，由 Shepherd 分别启动特权和无特权服务。每个 QEMU 客机使用两个虚拟 CPU 和 2 GiB 内存，从源码构建 hello、以不同用户安装、检查辅助组和只读 store，并通过 `/proc` 核对正在运行的可执行文件。此测试不切换宿主服务。

### Linux 隔离测试

具备用户和挂载命名空间、`/dev/net/tun` 的专用测试机可运行 `make check-linux`。Linux 和 SSH 测试会自动从 Guix 包的输出中查找所需的静态程序。也可以通过 `RATTLE_TEST_BASH` 和 `RATTLE_TEST_BUSYBOX` 提供现成的可执行文件绝对路径。

| 环境变量 | 测试条件 |
| --- | --- |
| `RATTLE_TEST_GROUP` | 以 root 启动，指定独立的构建用户组 |
| `RATTLE_TEST_KVM=yes` | 可用的 kvm 组和对应的 subgid 授权 |
| `RATTLE_TEST_IPV6=yes` | IPv6 网关可达性和隔离 |
| `RATTLE_TEST_HOST_ALIAS` | 指向宿主回环接口的别名 |
| `RATTLE_TEST_USER` | 指定与构建账户分离的普通用户，检查失败目录的移交 |
| `RATTLE_TEST_SMALL_TMP` | 可用空间小于 8 MiB 的独立临时文件系统 |
| `RATTLE_TEST_AMBIENT=yes` | 服务账户拥有环境能力，检查辅助进程是否清除了它们 |

## 许可与来源

项目采用 [GPL-3.0-or-later](COPYING)。本仓库从 GNU Guix 工作树的 Rattle 实现拆出，Guix 基线为 `6b7bba90c1001749de4dbfb425b39f3c166199ea`。`schema.sql` 来自该版本的 `guix/store/schema.sql`。系统测试适配自 GNU Guix 的 `gnu/tests/base.scm`，复用其公开的 daemon 测试用例。

GNU Guix 系统测试原作者的版权声明如下。

- Copyright © 2016–2020, 2022, 2024–2026 Ludovic Courtès
- Copyright © 2018 Clément Lassieur
- Copyright © 2022, 2025 Maxim Cournoyer
- Copyright © 2022 Marius Bakke
- Copyright © 2024 Dariqq
