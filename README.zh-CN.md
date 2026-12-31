# nass3cp

[English](README.md) | 简体中文

`nass3cp` 通过一个短暂的 S3 兼容对象存储中转，把普通文件复制到 NAS，或从 NAS 复制到本机。NAS 服务只承担控制流量；文件数据由发送端上传至对象存储，再由接收端直接下载。当前提供 Cloudflare R2（推荐）和阿里云 OSS 配置示例。

```text
本机 ──HTTPS──► R2/S3 ──HTTPS──► NAS     # 上传到 NAS
NAS  ──HTTPS──► R2/S3 ──HTTPS──► 本机    # 从 NAS 下载
       本机 ◄──HTTPS，或加密覆盖网内的 HTTP──► NAS
```

复制功能支持单个普通文件，也支持在本机目录和 NAS 目录之间递归合并复制；另提供非递归的 NAS 目录列表功能。单文件上传和下载可用 `--mode parallel` 按 64 MiB 分块并发和断点续传。运行时仅需 Python 3.8+ 标准库，没有第三方 Python 依赖。

网页还支持可选的 [nathole 传输](docs/nathole.md)。只有在 NAS JSON 配置中显式设置 `nathole.enabled: true`，才会启动受管理的后台服务；未启用时不启动 nathole 进程、不初始化凭据，也不要求安装 submodule。在网页上传表单或下载按钮旁选择 **S3** / **nathole**，选择固定到该批文件，无须传输模式命令行参数。nathole 转发 nass3cp 的文件接口，每次传输一个文件，支持 SHA-256 校验和取消，不使用 S3 的 pipeline 或 parallel 模式。上传中断后可从已保存的偏移量续传，下载中断后需从头重试。新设备通过现有可信且经过认证的 NAS 控制信道注册，也可以导入既有 `tunnel-keys` 配对凭据。

如需在 iPhone Safari 中下载文件而不安装原生 App，可用 `git submodule update --init third_party/naswebrtc` 初始化可选的 [naswebrtc 网关](https://github.com/CalvinNeo/naswebrtc/blob/master/README.zh-CN.md)。这个独立的 Go 服务运行在 NAS 上，通过 Tailscale HTTPS 浏览目录和交换信令，文件内容通过 WebRTC 数据通道直传，直连失败时不回退到中继。当前 NAS 文件接口要求启用 `nathole.enabled: true`。

## 安全模型

- NAS API 使用密码认证。客户端默认在终端安全提示输入密码，不需要把密码保存在客户端配置或命令行历史中。
- Windows 客户端可在验证密码成功后，将其保存到当前登录用户的 Windows 凭据管理器；程序不保存解密密钥，也不会把明文密码写入项目目录。
- 控制通道可选择应用层 TLS 1.2+，或在 ZeroTier/OpenTier、已启用加密的 FRP 等可信隧道内使用 HTTP。后者必须显式传 `--no-tls`。
- 内网 IP 本身不提供加密；使用无 TLS 模式时，保密性和完整性完全由覆盖网络或隧道承担。密码会作为每个控制请求的 Bearer 凭证发送，因此绝不能在未加密网络上使用该模式。
- S3 Endpoint 和客户端拿到的预签名 URL 始终必须是 HTTPS；无 TLS 模式不会降低文件数据通道的要求。
- S3 Secret Access Key 只保存在 NAS 服务端；客户端只得到最长 1 小时、只允许操作单个分块的预签名 URL（URL 中的 Access Key ID 本身不是秘密）。
- 文件默认按 64 MiB 分块，落盘前校验端到端 SHA-256；目标文件通过同目录临时文件原子替换，失败时不会留下半个目标文件。
- 服务端只允许访问 `allowed_roots` 内的路径，默认拒绝覆盖已有文件。
- R2 会自动使用 AES-256 静态加密；OSS 示例则显式要求 AES-256 服务端加密。普通流水线传输完成或失败后立即删除对象；断点续传会保留已完成分块直到传输成功或服务端 TTL 到期。仍建议给中转前缀配置 1 天生命周期规则，处理断电等极端情况。

这里的“传输加密”由 HTTPS/TLS 和可选的加密覆盖网络共同提供；对象存储服务在接收请求时仍可看到明文内容。若威胁模型要求云厂商也无法看到内容，需要增加客户端侧 AEAD 加密；本项目没有用标准库自制密码算法。

## 安装

推荐直接保留完整项目目录，不安装到系统路径。在 NAS 项目根目录执行：

```bash
cp config/server.env.example config/server.env
chmod 700 bin/nass3cp bin/nass3cp-server
chmod 600 config/server.env
```

项目内的 `config/server.json` 默认就是无应用层 TLS 的密码模式，不需要证书。编辑它和 `config/server.env` 后即可启动。启动器会从当前项目的 `src/` 加载代码并自动读取项目内配置，不需要 virtualenv、`pip install` 或 systemctl。仍需 TLS 时可以参考 `examples/server.cloudflare-r2.json`。

如果希望安装成系统命令，原来的 `python3 -m pip install /path/to/nass3cp` 方式仍然可用，此时命令名是 `nass3cp` 和 `nass3cp-server`。

## Cloudflare R2 准备（推荐）

1. 开通 R2 并创建一个专用于 `nass3cp` 的私有 Standard Bucket，位置可选择 Asia-Pacific。
2. 为前缀 `nass3cp/` 增加“1 天后删除”的生命周期规则。
3. 创建仅限这个 Bucket 的 **Object Read & Write** R2 API Token，保存只显示一次的 Access Key ID 和 Secret Access Key。
4. 记录 Account ID；S3 Endpoint 是 `https://ACCOUNT_ID.r2.cloudflarestorage.com`，SigV4 Region 固定填写 `auto`。

Cloudflare R2 支持本程序使用的 SigV4 预签名 PUT、GET 和 DELETE。R2 示例会在签名中加入官方示例使用的 `X-Amz-Content-Sha256=UNSIGNED-PAYLOAD`。它不支持 OSS 示例中的 `x-amz-server-side-encryption` 请求头，因此 R2 配置的 `put_headers` 必须保持为空；R2 会自动加密所有静态对象和元数据。

完整的账号点击步骤、最小权限设置、生命周期规则和上线检查见 [`docs/cloudflare-r2.md`](docs/cloudflare-r2.md)。

官方文档：[R2 API Token](https://developers.cloudflare.com/r2/api/tokens/)、[预签名 URL](https://developers.cloudflare.com/r2/api/s3/presigned-urls/)、[数据安全](https://developers.cloudflare.com/r2/reference/data-security/)。

## 阿里云 OSS 准备（可选）

1. 创建一个私有、标准存储（本地冗余）的 Bucket；地域尽量靠近 NAS 和客户端。
2. 在 Bucket 中启用 OSS 完全托管的 AES-256 默认加密。
3. 给前缀 `nass3cp/` 增加“1 天后删除”的生命周期规则。程序通常会立即删除对象，这条规则只是兜底。
4. 创建独立 RAM 用户，只授予该 Bucket 中转前缀的 `oss:GetObject`、`oss:PutObject`、`oss:DeleteObject` 权限，不要使用主账号 AccessKey。

最小 RAM 策略示例（替换 Bucket 名）：

```json
{
  "Version": "1",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": ["oss:GetObject", "oss:PutObject", "oss:DeleteObject"],
      "Resource": ["acs:oss:*:*:YOUR_BUCKET/nass3cp/*"]
    }
  ]
}
```

阿里云提供 S3 兼容 Endpoint，例如杭州为 `https://s3.oss-cn-hangzhou.aliyuncs.com`。本项目自己实现 SigV4，且发送固定 `Content-Length`，不使用 OSS 不支持的 `aws-chunked` 编码。

## 服务端配置

项目内的 [`config/server.json`](config/server.json) 已是“Cloudflare R2 + 无应用层 TLS + 密码认证”模板。修改其中的 Account ID、Bucket、NAS 路径和监听地址，再从 [`config/server.env.example`](config/server.env.example) 创建不会提交到 Git 的 `config/server.env`：

```text
NASS3CP_PASSWORD=用密码管理器生成的高强度随机密码
CLOUDFLARE_R2_ACCESS_KEY_ID=...
CLOUDFLARE_R2_SECRET_ACCESS_KEY=...
```

如果继续使用阿里云，则复制 [`examples/server.aliyun.json`](examples/server.aliyun.json)，并设置：

```bash
export NASS3CP_PASSWORD='用密码管理器生成的高强度随机密码'
export ALIBABA_CLOUD_ACCESS_KEY_ID='LTAI...'
export ALIBABA_CLOUD_ACCESS_KEY_SECRET='...'
```

配置里的 `${NAME}` 只有在整个 JSON 字符串恰好是该占位符时才会展开。项目启动器以数据文件方式读取 `config/server.env`，不会把它作为 shell 脚本执行；外部已有环境变量优先。实际密钥文件已经列入 `.gitignore`。

`auth.password` 既可以直接写字符串，也可以像模板一样引用项目内 `server.env` 的 `${NASS3CP_PASSWORD}`。推荐后者，避免误把密码提交到 Git。旧版的 `auth.token` 和 `NASS3CP_TOKEN` 仍兼容。

`config/server.json` 默认不使用应用层 TLS，并监听 `0.0.0.0:9443`。这会接受所有网卡上的连接；请用 NAS 防火墙把 TCP 9443 限制到覆盖网络网段，或者把 `listen` 改成 NAS 的覆盖网络虚拟 IP。仅供同机 FRP 使用时可以改成 `127.0.0.1`。

启动并先检查配置：

```bash
./bin/nass3cp-server --check-config
./bin/nass3cp-server --check-s3
./bin/nass3cp-server
```

`--check-s3` 会通过配置的中转服务 PUT 一个几十字节的临时对象、GET 校验并 DELETE；它用于确认 Endpoint、Bucket、凭证和权限确实可用。

默认配置监听 `0.0.0.0:9443`。建议通过 NAS 防火墙限制来源，或改为只监听 NAS 的覆盖网络虚拟 IP。

需要退出 SSH 后继续运行时，先执行 `mkdir -p run`，再使用 `nohup ./bin/nass3cp-server >run/nass3cp.log 2>&1 &`。完整的启动、PID、日志和停止命令见 [`docs/cloudflare-r2.md`](docs/cloudflare-r2.md)。SigV4 对时钟敏感，请确保 NAS 时间已自动同步。

## 使用

Windows 不会执行无扩展名文件中的 shebang，请使用项目内的 `bin\nass3cp.cmd`。它会依次寻找 `py -3`、`python` 或 `python3`，并要求 Python 3.8+。例如在 PowerShell 中从 NAS 下载到当前目录：

```powershell
.\bin\nass3cp.cmd --no-tls --host 10.10.10.2 --port 9443 `
  nas:/volume1/share/movie.mkv .
```

如果 Python 没有加入 `PATH`，可以只为当前 PowerShell 会话指定解释器：

```powershell
$env:NASS3CP_PYTHON = "C:\Path\To\Python\python.exe"
.\bin\nass3cp.cmd --no-tls --host 10.10.10.2 nas:/volume1/share/movie.mkv .
```

Linux 和 macOS 继续使用下面的无扩展名启动器。

覆盖网络模式下，本机上传到 NAS：

```bash
./bin/nass3cp --no-tls --host 10.10.10.2 --port 9443 \
  ./movie.mkv nas:/volume1/share/movie.mkv
NAS password:
```

从 NAS 下载到本机：

```bash
./bin/nass3cp --no-tls --host 10.10.10.2 --port 9443 \
  nas:/volume1/share/movie.mkv ./movie.mkv
NAS password:
```

### 单文件传输模式与断点续传

默认的 `--mode pipeline` 严格按块顺序消费，S3 中最多保留 `--inflight` 个尚未确认的块。`--mode parallel` 则把所有未完成块作为独立任务放入滚动任务池，不受 `--inflight` 限制，但任意时刻实际执行的 S3 请求仍最多为 `--jobs` 个；它同时启用本地块清单和断点续传。上传和下载都支持。传输被网络错误、进程退出或 `Ctrl+C` 中断后，在 `transfer_ttl_seconds`（默认 24 小时）内重新运行完全相同的命令：

```bash
./bin/nass3cp --no-tls --host 10.10.10.2 --mode parallel \
  ./movie.mkv nas:/volume1/share/movie.mkv

./bin/nass3cp --no-tls --host 10.10.10.2 --mode parallel \
  nas:/volume1/share/movie.mkv ./movie.mkv
```

原有的 `--resume` 仍可使用，等价于 `--mode parallel`。

客户端会在本地保存隐藏的 JSON 块清单。上传清单位于源文件旁，名称为 `.<文件名>.nass3cp-upload.json`；下载清单位于目标旁，名称为 `.<文件名>.nass3cp-download.json`，并配套一个 `.<文件名>.<随机值>.nass3cp-part` 临时文件。清单记录传输 ID、文件身份、分块大小，以及每个已完成块的 SHA-256。下载块按索引写入临时文件的固定偏移，因此并发时即使后面的块先完成，也能在下一次只请求缺失或校验失败的块。完整文件通过端到端 SHA-256 校验并原子落盘后，这些本地文件会自动删除。

并行断点续传要求客户端和 NAS 服务端都升级到支持该协议的版本，且只用于非压缩的单文件复制，不能和 `--recursive` 一起使用。为了让下一次仍能取得已完成块，`parallel` 模式不会在中断时主动清理中转对象；S3 峰值占用最多可接近整个文件大小，成功后会立即清理，过期传输则由服务端 TTL 和 Bucket 生命周期规则兜底。续传清单与当前主机、源/目标路径、文件大小和修改时间绑定；源文件发生变化时程序会拒绝误续传，删除清单即可明确地从头开始。

列出 NAS 目录（不经过 S3，也不会产生对象存储请求）：

```bash
./bin/nass3cp --no-tls --host 10.10.10.2 --port 9443 \
  ls nas:/volume1/share
NAS password:
```

输出依次显示类型（`d` 目录、`-` 普通文件、`l` 符号链接）、文件字节数、修改时间和名称。目录名以 `/` 结尾，符号链接以 `@` 结尾。`ls nas:` 可列出 `allowed_roots` 第一项的根目录；列表不递归，大目录由客户端自动分页获取。

### 在本机网页中浏览 NAS 文件

使用 `browse` 连接 NAS，认证成功并确认起始目录可读后，会在本机启动网页并自动打开浏览器：

```powershell
.\bin\nass3cp.cmd --no-tls --host 10.10.10.2 browse nas:/volume1/share
```

Linux / macOS：

```bash
./bin/nass3cp --no-tls --host 10.10.10.2 browse nas:/volume1/share
```

省略目录（`browse`）或使用 `browse nas:` 时，从 `allowed_roots` 第一项开始。密码输入、`--password-file`、TLS 和 Windows 的 `--remember-password` 等选项与 `ls` 一致。

网页采用 Finder 式布局：左侧是共享目录，文件表格上方只保留一条紧凑工具栏。**Go to folder**、**Search files** 和 **Upload files** 按需弹出，不挤占列表高度。使用 **Ctrl/Cmd+K** 搜索，**Ctrl/Cmd+Shift+G** 输入路径，**Escape** 关闭弹窗。选中文件后，底部状态栏才显示下载操作。**Transfers** 打开上传与下载进度抽屉，角标提示待完成任务或错误。界面仅保留一种文件表格，不提供列表或图标大小的视图切换。

网页界面使用英文，显示名称、类型、大小、创建时间和修改时间。可以点击文件夹进入、返回上一级、切换共享根目录、输入 NAS 路径、刷新和翻页，每页最多 100 项。大小使用 B / KiB / MiB 等单位，鼠标悬停可查看精确字节数；目录不递归计算大小。符号链接仅列出，不能作为文件夹打开或勾选下载。图片和视频也作为普通文件列出，暂不提供缩略图或预览。

日期按运行客户端的本机时区显示。创建时间只使用文件系统和 Python 提供的真实创建时间；不支持该字段的 NAS（包括不少 Linux 环境）显示“N/A”，不会把 Unix 的 `ctime` 当作创建时间。旧 NAS 服务仍可使用基本列表；更新 NAS 服务后才会提供新增的创建时间、共享根目录和准确的上级目录信息。

默认网页地址为 `http://localhost:8765/`，首次访问请使用命令行输出的**完整会话链接**。`--web-port` 可指定其他端口，`0` 自动选择空闲端口；`--no-browser` 只打印链接，适合手动打开浏览器：

```powershell
.\bin\nass3cp.cmd --no-tls --host 10.10.10.2 --web-port 0 --no-browser browse nas:
```

保持命令行运行，按 `Ctrl+C` 关闭网页服务。服务仅监听 `127.0.0.1`，每次启动生成独立的本机会话凭证；NAS 密码保留在客户端进程中，不发送到网页。浏览只通过控制 API 读取目录，不使用 S3，不上传或下载文件内容，访问范围仍由 NAS 的 `allowed_roots` 限制。

### 在网页中上传本地文件

先打开目标 NAS 文件夹，点击工具栏的 **Upload files** 图标，在弹窗中选择一个或多个本地文件，再点击 **Upload files**。文件会直接写入 **Upload to** 旁显示的目录。支持中文等 Unicode 文件名和空文件。已有的同名文件或文件夹不会被覆盖；遇到重名时，请先重命名本地文件或选择其他目标目录。上传整个文件夹仍使用命令行递归复制。

**Transfers** 抽屉中的 **Uploads** 表格显示每个文件的目标路径、状态、进度、字节数、传输速度，以及取消或重试操作。使用 nathole 传输的上传项同样有 **Details** 按钮，展开后显示与下载项相同的链路状态。链路状态面板还会显示传输层的实时状态（拥塞窗口、在途包数、平滑 RTT、RTT 抖动、重传超时、重传次数、近期重传占比、乱序缓冲、折算在途包数和吞吐量）、传输层配置（包大小、窗口、队列容量、选择性确认范围、限速上限和单流信用），并在 NAS 提供时显示 NAS 的 CPU、负载、内存以及 NAS 侧的同类指标。**NAS link poll** 显示 NAS 是否应答了链路请求；NAS 已应答但其隧道进程没有上报传输采样时，会显示 **NAS transport stats**。文件先从浏览器流式发送到本机服务，再通过所选方式传输。只有 NAS 完成 SHA-256 校验并原子落盘后，才显示 **Uploaded to NAS**。**Transfers** 抽屉标题栏中的 **Refresh folder** 会根据当前目录中的 `.nass3cp-direct-*.json` 状态文件重建被中断的 nathole 上传；目录自带的刷新按钮用于重新加载列表以查看新文件。被中断的任务在 **Resume again** 旁边还会多一个 **Cancel**，只删除与该任务匹配的 `.part` 和 `.json` 文件。如果有直传正在进行，或 NAS 未确认删除，任务会留在队列中供重试。上传会保留浏览器提供的文件修改时间。

上传队列独立于下载队列，**一次处理一个文件**。本机最多暂存一个完整的上传文件，其余排队任务只保存元数据。`--jobs` 和 `--inflight` 控制当前文件的分块并发和 S3 窗口。队列最多保留 1,000 条记录。本机接收使用有界缓冲，不会将整个文件读入 JavaScript 内存。操作系统临时目录所在磁盘需要有足够空间容纳当前文件。完成、失败、取消或正常关闭服务后，会删除独立的 `nass3cp-browser-upload-*` 目录及其中的 `.nass3cp-part` 文件；强制结束进程可能留下临时文件。

文件仍在等待本地数据或接收中时，请保持页面打开。已经被本机服务完整接收的文件，在刷新或切换目录后仍会继续传输，页面会恢复显示状态。浏览器无法在刷新后恢复对尚未接收的本地文件的访问权限，需要重新选择同一批文件以接续匹配的等待任务，或将它们取消。失败文件可以重试；刷新后需重新选择。队列不会跨 `browse` 重启保留，但 **Refresh folder** 可以根据当前目录中留下的状态文件重建被中断的 nathole 上传并继续传输。NAS 密码仍只保存在本机客户端进程中。上传复用现有 NAS 上传 API，受 `allowed_roots`、文件系统权限和 `max_file_size` 限制。

在 nathole 上传和下载的 **Details** 中，**Client HMAC failures** 和 **NAS HMAC failures** 分别显示当前隧道两端的「校验失败数 / 实际校验的入站包数（失败率）」。例如 `2 / 40 (5.00%)` 表示 40 个受检包中有 2 个未通过认证。计数按隧道累计，重连时重置，不按文件清零。旧版进程未上报时不显示对应行。

**Details → Copy** 会保留文件平均速度；采样足够时，还会显示峰值速度、两端隧道进程的 CPU（100% 表示一个核心）、各自最忙时段的 DATA 包率和平均载荷、发送受限原因、采样期间的重传和 HMAC 校验统计。完成后仍可查看，重试时重置。短文件可能在两次采样之间传完。下方 **Live tunnel** 单独显示共享隧道的实时状态。超时分布、ACK 耗时、事件循环延迟和 UDP 包号缺口可以辅助定位问题，但不能直接证明网络丢包。单文件耗时涵盖排队、准备、哈希、传输、NAS 写入和同步，或交付给浏览器等阶段。标有 `incl.` 的耗时已包含在对应总耗时中。详见[指标解读](docs/nathole.md#performance-in-details)。

nathole 隧道分批处理已到达的 UDP 包和待写入的 TLS 数据，每个数据包仍立即单独确认。更新两端的子模块并重启隧道进程即可使用这些优化。详见[回环实测与平台限制](docs/nathole-performance.md#tunnel-throughput-with-immediate-acks)。

新隧道的 **Maximum packets in flight** 设置的是上限，不是首批发送量。发送端最多从 4 个包起步，根据实际交付速率和 RTT [动态调整窗口](docs/nathole.md#adaptive-send-windows)。默认上限为 1,024 包；已保存的 256 等限制仍然有效，对端未通告接收能力时上限不超过 256 包。**Details** 分别显示两端的动态窗口和协商上限。

**Settings** 接受正整数偏好值，限速和单流额度填 `0` 分别表示不限速和自动调整。NAS 可在 `nathole` 配置中设置 `chunk`、`window`、`queue`、`buffer_budget_mib` 和 `credit`。客户端和 NAS 各自设置本端每个队列或窗口的载荷预算（默认各 128 MiB），不是整个进程的内存上限。默认 DATA 载荷仍为 1,200 字节。增大下载包需要 NAS 请求更大的载荷，且客户端允许接收。大包可能分片或被丢弃。对端能力、报文格式、内存和打洞预算仍然生效，详见[传输设置](docs/nathole.md#transport-settings)。

**Stream credit** 默认为 `0`（自动），随动态窗口调整，不超过协商上限。已保存的非零值（包括 1 MiB）仍作为固定设置；改为 `0` 后，下次建立隧道时启用自动调整。每个数据包仍立即单独认证确认。缺口之后有 3 个不同的包被确认时，可在超时前触发[快速重传](docs/nathole.md#loss-recovery-and-stream-credit)。**Details** 显示两端的单流额度目标，以及总重传中有多少次是快速重传。

### 在网页中选择文件下载

在目录列表或搜索结果中勾选普通文件，点击 **Download selected**。同一标签页内切换目录或翻页会保留选择。每个文件独立下载，复用现有的 S3 流水线，以及分块和完整文件的 SHA-256 校验。网页 UI 暂不支持下载文件夹；命令行仍支持递归复制。

**Transfers** 抽屉中的 **Downloads** 表格为每个文件显示一行，包括状态、进度、字节数、平均传输速度，以及取消或重试操作。状态会区分从 NAS 经 S3 下载、校验和发送给浏览器。刷新或切换本地页面后会恢复队列。最终 **Sent to browser** 表示本地服务已发送完整文件；实际保存结果请查看浏览器下载列表。保存位置与提示行为由浏览器的下载设置决定。如果浏览器拦截自动下载或多个文件下载，可以允许本地页面下载，或点击 **Save file** 手动保存。

使用 nathole 传输的下载项，在操作列会多一个 **Details** 按钮。点击后在该行下方展开链路状态：隧道状态、协调器、房间、NAS 身份、本地入口、对端地址、平均往返时间、已验证的往返次数、上次打洞结果、打洞轮次与策略、协调器看到的公网映射、重试次数、双向 TLS、本机 NAT 类型及其映射和过滤行为，以及上一条隧道的收发字节和重传数。隧道进程复用打洞成功那一轮的映射样本，在通路验证通过后才在后台探测过滤行为；协调器不支持过滤探测时，过滤类型显示 unknown。详情只包含这些结构化字段，不显示日志原文、密钥路径或任何凭据。面板文本可以直接选中复制，右上角的 **Copy** 按钮会把全部字段按每行一条 `Label: value` 复制到剪贴板。

文件并发数默认 **1**，可在本地 `config/client.env` 中配置，范围为 1–8：

```dotenv
NASS3CP_DOWNLOAD_CONCURRENCY=1
```

命令行参数优先于该配置：

```powershell
.\bin\nass3cp.cmd --no-tls --host 10.10.10.2 --download-concurrency 2 browse nas:/volume1/share
```

`--jobs` 和 `--inflight` 仍分别控制**每个文件**的分块并发和 S3 窗口；增大文件并发会相应增加资源需求。文件会占用并发槽位，直到浏览器接收完成、被取消，或待保存链接在 10 分钟后过期，以限制本地暂存文件数量。队列最多保留 1,000 条文件记录；尚未结束的重复下载会被忽略。刷新页面会保留队列，重启 `browse` 命令则不会恢复。

客户端在本机操作系统临时目录下为每个文件建立独立目录，准备期间始终使用 **`.nass3cp-part`** 后缀。校验通过后才会以原文件名交给浏览器，Windows 不支持的文件名字符会被替换。浏览器负责管理其自身的未完成下载。发送完成、取消、失败、过期或正常关闭服务后，会删除暂存文件。本机磁盘需要容纳暂存文件和浏览器保存的副本；强制结束进程可能留下 `nass3cp-browser-download-*` 临时目录。网页不会使用 JavaScript Blob 把大文件完整装入内存。下载使用 S3；浏览和搜索仍只读取元数据。

网页下载中，每个分块校验通过并由客户端确认后，就会从 S3 删除。确认操作只给这次删除很短的预算：中转服务响应慢或删除失败时，仍会释放该分块并继续传输，残留对象由后续清理检查或 Bucket 生命周期规则删除。下载失败或取消时，会请求清理剩余分块。如果客户端无法连接 NAS，则由流水线空闲超时和过期任务回收处理，使用 `transfer_ttl_seconds`，默认距任务最后更新 86,400 秒。服务端的过期检查循环间隔为 60 秒。S3 删除失败时，会保留持久化任务记录，在后续检查中重试，重启后也能继续；只有清理成功才删除任务记录。这些检查要求 NAS 服务正在运行，并且具备删除 S3 对象的能力。NAS 离线时，Bucket 生命周期规则提供独立兜底。如果只是最后交给浏览器保存时失败，已校验的本地缓存会在待保存窗口内保留，此时流水线的 S3 分块已经删除。命令行 `--mode parallel` 会有意保留中断任务的分块供续传，不影响上述网页行为。

### 搜索文件

点击工具栏的 **Search files** 打开搜索框，它会递归搜索当前目录及其子目录中的普通文件名，支持中文等 Unicode 字符；不读取文件内容，也不跟随符号链接或 Windows junction。默认按不区分大小写的普通文本子串匹配。勾选 **Regex** 使用 Python 正则语法，勾选 **Case sensitive** 区分大小写。例如：

- 普通文本 `报告`：匹配文件名中包含“报告”的文件。
- 正则 `报告.*\.pdf$`：匹配名称中包含“报告”并以 `.pdf` 结尾的文件。
- 正则 `\.(jpg|png|mp4)$`：查找对应扩展名的文件。

正则匹配的是单个文件名，不是完整路径，使用 `^` 和 `$` 可限定整个名称。结果逐批显示相对路径、大小和日期；**Open folder** 打开所在目录，**Cancel** 停止任务。同一页面刷新会恢复搜索进度，不会重新扫描。此功能要求本机客户端和 NAS 服务端都更新到支持搜索的版本。

在 NAS 的 `config/server.json` 中添加或调整下面的顶层配置，重启 NAS 服务后生效；旧配置省略它时也使用这些默认值：

```json
"search": {
  "entries_per_second": 50,
  "max_results": 1000,
  "regex_timeout_ms": 100,
  "batch_size": 200,
  "max_pending_dirs": 2048,
  "exclude_dirs": []
}
```

| 参数 | 默认值 | 含义 |
|---|---:|---|
| `entries_per_second` | 50 | 每秒最多处理的目录项数，范围 1–10000；打开目录、结束目录迭代也消耗限速间隔，不积累突发额度。 |
| `max_results` | 1000 | 达到此结果数量后停止并明确标记 **Result limit reached**，范围 1–10000。缩小目录或搜索条件可继续查找。 |
| `regex_timeout_ms` | 100 | 单次正则编译或匹配的墙钟时间上限，范围 1–5000 毫秒；超时终止搜索并保留已获得的结果。 |
| `batch_size` | 200 | 一个目录每轮最多处理的条目数，范围 1–10000；处理完一批后给其他活跃目录机会。默认速度下约 4 秒一批，慢 I/O 时会更久。 |
| `max_pending_dirs` | 2048 | 尚未打开的目录队列上限，范围 1–16384；队列满时局部改用深度优先，避免无限占用内存，不会因为队列满而丢弃目录。 |
| `exclude_dirs` | `[]` | 可选的子目录名称列表，例如 `["node_modules", ".git"]`。名称按大小写精确匹配，支持中文，不是路径或正则；最多 256 项。默认不排除，显式选择的搜索起始目录也不排除。 |

遍历优先从队列取出较浅的目录，在最多 16 个已打开目录之间分批轮转；暂停的目录保留迭代位置，恢复时不会重新扫描。这能尽早覆盖不同目录，而不必先扫描完一个很深的子树。它不是严格逐层 BFS：轮转允许尚未读完的父目录与子目录交替扫描，队列压力下会局部使用 DFS。局部 DFS 仍受 128 层深度限制，总打开目录句柄数不超过 144；不会创建磁盘任务队列或额外的扫描线程。较大的批次减少目录切换，较小的批次改善结果响应；全局扫描限速在轮转和 DFS 期间都保持生效。

NAS 全局同时最多运行一个搜索，更多任务会提示忙碌。扫描和正则匹配在独立进程执行，Unix 上尽力降低其 CPU 调度优先级；扫描不预先统计整棵目录树，只在匹配后读取文件元数据。目录遍历的打开句柄数有上限，无法读取、过深、符号链接及其他非普通条目会跳过并显示计数。搜索连续 60 秒没有收到进度请求会自动取消；已结束任务最多保留 4 个、最长 10 分钟，NAS 重启后不恢复。关闭本机 `browse` 或 NAS 服务也会取消相关运行任务。

网页紧凑显示已扫描条目、已完成 / 已发现目录、匹配数、耗时、扫描限速和估算百分比；当前目录、队列情况及估算说明可展开 **Search details** 查看。配置了排除目录时，排除名称和计数始终可见。估算百分比参考已完成目录的平均条目数，以及未完成目录中已扫描的条目数，发现新目录时可能回退；由于没有预先统计总量，它只能作为粗略参考。采样不足时显示持续扫描状态，只有扫描结束才显示 100%。达到结果上限、取消或失败时不会表示已完成整棵目录树。

50 项/秒是保守的初始设置，并非针对具体 NAS 的实测结论，也不是磁盘 IOPS 或 CPU 占用的硬限制。机械硬盘繁忙时可以降到 10–20；确认资源余量后再逐步提高。调优时可以提供 CPU 型号、内存容量、磁盘类型，以及搜索期间的系统负载，不需要提供 NAS 登录信息。

### 递归复制目录

`-r`（或 `--recursive`）会先扫描完整的源目录和目标目录，再把源目录的内容合并到指定的目标根目录。本机上传到 NAS：

```bash
./bin/nass3cp --no-tls --host 10.10.10.2 -r \
  ./photos nas:/volume1/share/photos
```

从 NAS 下载到本机：

```bash
./bin/nass3cp --no-tls --host 10.10.10.2 -r \
  nas:/volume1/share/photos ./photos
```

这里采用“目标就是合并根”的语义：上例会把 `./photos` 中的相对路径直接放进 NAS 的 `photos/`，不会再自动追加一层源目录名。目标根不存在时会创建，空目录也会保留。递归命令中的 `nas:` 可直接表示 `allowed_roots` 第一项的根目录。

发送前会按相对路径检查目标。目标上已有同名普通文件时直接跳过，即使两边大小或内容不同也不会覆盖；递归模式因此不能与 `--overwrite` 同用。源文件与目标目录同名、源目录与目标非目录同名等结构冲突，会在开始创建目录或传输文件前统一报错。每个文件开始前还会再次检查并跳过扫描后新出现的同名文件。符号链接、设备、socket 等非普通源条目不会跟随，而是计入跳过统计。每个文件继续使用临时文件、SHA-256 校验和原子落盘，但整个目录复制不是事务：如果中途发生网络或磁盘错误，已经完成的文件会保留，重新运行 `-r` 即可跳过它们并继续其余文件。

递归策略默认为 `--rpolicy=auto`。它通过不区分大小写的后缀名识别通常压缩收益较高的文本、源码、日志、CSV/JSON/XML、SQL/SQLite 等文件，优先处理这些候选文件，并用 gzip 临时压缩；只有压缩结果确实小于原文件才通过 S3 发送压缩数据。接收端校验压缩数据和还原内容的两份 SHA-256，最终文件名、内容和修改时间保持原样。图片、视频、音频和已有压缩包等默认原样发送。使用 `--rpolicy=raw` 可关闭这项判断，让所有普通文件原样中转：

```bash
./bin/nass3cp --no-tls --host 10.10.10.2 -r --rpolicy=raw \
  ./photos nas:/volume1/share/photos
```

`auto` 会先在发送端生成一个完整的临时 gzip 文件，因此本机上传需要本机临时目录有足够空间，NAS 下载则需要 NAS 的 `state_dir` 有足够空间。可正常处理的完成、失败和取消路径会删除临时文件；如果本机进程被直接强杀，操作系统临时目录中可能留下一个 `nass3cp-*.gz` 文件。递归复制需要客户端和 NAS 服务端都升级到支持这些接口的版本。

增加 `--dry` 可以只生成计划，不创建目录、不上传或下载文件，也不创建 S3 对象；它仍会认证并通过控制 API 读取 NAS 目录。输出包括源文件数、全部普通文件的原始总字节数、已有目标的跳过字节数、预计传输的原始字节数、自动压缩候选、待创建目录、非普通条目和路径冲突：

```bash
./bin/nass3cp --no-tls --host 10.10.10.2 -r --dry \
  ./photos nas:/volume1/share/photos
```

`--dry` 只用于递归复制，必须和 `-r` 一起使用。统计中的“原始大小”不是预估压缩量，也不是 S3 计费存储量；它是扫描时所有普通源文件大小的精确求和。

这里的 `10.10.10.2` 要换成 NAS 的 ZeroTier/OpenTier IP；如果使用 FRP，则换成加密隧道提供的本地入口地址。密码输入不会回显。

### 在 Windows 中记住密码

第一次连接时增加 `--remember-password`。客户端会先向 NAS 验证密码，只有认证成功才写入当前用户的 Windows 凭据管理器：

```powershell
.\bin\nass3cp.cmd --no-tls --host 10.10.10.2 --remember-password ls nas:
```

以后对相同主机、端口和连接安全模式执行复制或 `ls` 时会自动读取，不再提示输入。显式传入的 `--password-file`、`NASS3CP_PASSWORD` 或兼容的旧参数优先级更高。

密码改变时，可以忽略旧值并验证、覆盖保存新密码：

```powershell
.\bin\nass3cp.cmd --no-tls --host 10.10.10.2 `
  --no-saved-password --remember-password ls nas:
```

删除保存的密码（安全模式参数应与保存时一致）：

```powershell
.\bin\nass3cp.cmd --no-tls --host 10.10.10.2 --forget-password
```

验证过的 HTTPS、`--insecure` HTTPS 和 `--no-tls` 会使用彼此独立的凭据项，防止较弱连接自动复用较强连接下保存的密码。Windows 凭据保护可以防止其他系统用户直接读取，但不能防御已经以当前 Windows 用户身份运行的恶意程序。非 Windows 平台或没有交互式用户凭据会话的定时任务仍应使用 `--password-file`，或在项目内创建 `config/client.env` 并设置 `NASS3CP_PASSWORD`。

TLS 模式仍然可用：

```bash
./bin/nass3cp --host nas.example --port 9443 --ca-file nas-ca.crt \
  ./movie.mkv nas:/volume1/share/movie.mkv
```

复制时恰好一个路径参数必须以 `nas:` 开头。NAS 相对路径以 `allowed_roots` 的第一项为基准；绝对路径也必须位于某个允许根目录中。单文件复制遇到已有目标时默认报错，明确传 `--overwrite` 才会替换；递归复制始终跳过已有同名普通文件。两个传输模式的客户端 S3 请求并发数都由 `--jobs` 控制，默认 2，范围 1–16。`ls` 同样只能访问这些允许根目录。

默认的 `--mode pipeline` 使用有界分块流水线。`--inflight` 控制允许同时存在于 S3 中、尚未被接收方确认的最大分块数，默认 3，范围 1–128；接收方严格按索引顺序校验、写入并确认分块。默认 64 MiB 分块配合 `--inflight 3` 时，单个正常传输的云端峰值约为 192 MiB，而不再等于整个文件大小；同时运行多个复制进程时，各自的窗口会叠加。`--mode parallel` 会改为独立调度全部未完成块并保留已完成块，此时 `--jobs` 是实际并发上限，`--inflight` 不参与控制。普通单文件传输与旧服务端混用时会自动回退到原来的整文件中转协议；并行断点续传、递归目录与透明压缩要求两端均为新版。

复制时默认显示实时进度条、已传输大小、速度和预计剩余时间。流水线阶段会显示经 S3 复制的整体进度；使用 `--quiet` 可以关闭进度输出。终端内会原地刷新，重定向到日志时则按行记录进度。

`--insecure` 仍会加密控制流量，但不验证 NAS 身份，可能遭受中间人攻击，仅用于临时排障。

## 约 1 GiB 的 Cloudflare R2 费用

R2 Standard 当前每月免费额度包括 10 GB-month 存储、100 万次 Class A 操作和 1000 万次 Class B 操作，并且从 R2 直接流出公网免费。默认 64 MiB 分块的一次 1 GiB 复制约产生 16 次 PUT、16 次 GET 和 16 次免费 DELETE；对象在接收方确认后立即删除，所以存储用量取决于流水线窗口而不是当月累计传输量。如果账号当月仍在免费额度内，总成本通常为 **$0**。

免费额度只适用于 Standard。不要为临时中转使用 Infrequent Access，因为它没有这份免费额度，还存在数据读取费和 30 天最短存储期。价格会调整，最终以 [Cloudflare R2 定价](https://developers.cloudflare.com/r2/pricing/) 为准。

## 约 1 GB 的阿里云费用

以下按 2026-09-12 中国内地公共云、标准本地冗余、按量付费、普通公网 Endpoint、没有资源包或免费额度估算：

| 项目 | 1 GB 单次复制 |
|---|---:|
| 上传到 OSS | ¥0（流入免费） |
| 从 OSS 公网下载，00:00–08:00 | 约 ¥0.25 |
| 从 OSS 公网下载，08:00–24:00 | 约 ¥0.50 |
| 临时存储 1 小时 | 约 ¥0.000167 |
| 16 PUT + 16 GET + 约 16 DELETE | 免费额度外也仅约 ¥0.000048 |
| 合计 | 闲时约 ¥0.2502；忙时约 ¥0.5002 |

上传到 NAS 和从 NAS 下载的价格基本相同：两者都是一次免费流入 OSS，再有一次 OSS 公网流出。重试会重复产生流出流量；使用传输加速 Endpoint 还会叠加传输加速费，所以示例没有开启。标准存储当前每月每地域前 500 万次 PUT、前 2000 万次 GET 免费，实际小规模使用的请求费通常为零。

价格会调整，最终以阿里云账单为准：[OSS 价格详情](https://cn.aliyun.com/price/detail/oss)、[流量费用说明](https://help.aliyun.com/zh/oss/traffic-fees)、[存储费用说明](https://help.aliyun.com/zh/oss/storage-fees)、[使用 AWS SDK/S3 API 访问 OSS](https://help.aliyun.com/zh/oss/developer-reference/use-aws-sdks-to-access-oss)。

## 测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

## 参与开发

项目结构、开发命令和维护约定见 [AGENT.md](AGENT.md)。README 提供英文和简体中文版本，涉及使用方式的变更应同步更新两者。其他文档、代码注释和文档字符串统一使用英文；用于验证 Unicode 支持的测试数据可保留原始字符。
