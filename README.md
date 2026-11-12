# gelbooru_downloader

按标签从 Gelbooru 下载原文件和帖子元数据。支持并行下载，中断后可用同一份配置继续。

## 快速开始

需要 Python 3.12 或更高版本，无需安装第三方依赖。首次使用时，在项目目录运行：

```powershell
Copy-Item config.example.json config.json
```

编辑 `config.json`。例如，最多新增 20 个帖子，同时下载最多 4 个：

```json
{
  "tags": ["landscape", "rating:general"],
  "limit": 20,
  "parallel_downloads": 4
}
```

```powershell
python gelbooru_downloader.py
```

脚本默认读取与它同目录的 `config.json`。可以用 `python gelbooru_downloader.py --config PATH` 指定其他配置文件。

## 配置

| 字段 | 默认值 | 可用值 |
| --- | --- | --- |
| `tags` | 必填 | 包含一到两个字符串的数组，如 `["landscape"]` 或 `["landscape", "rating:general"]`。每个元素是一个不含空白的 Gelbooru 标签。 |
| `exclude` | `[]` | 要排除的 Gelbooru 标签或搜索元标签，如 `["comic", "animated"]`。每项填写一个不含空白的查询词，由程序添加前导 `-`。匹配任一排除项的帖子会从搜索结果中去掉。 |
| `limit` | `0`（不限量） | 非负整数。设为 `0` 或省略时不限量。正整数（如 `20`）表示本次最多成功新增的帖子数，跳过和失败的帖子不占名额。 |
| `parallel_downloads` | `1` | 正整数，表示下载 worker 总数。`1` 表示串行。 |
| `output_root` | `"downloads"` | 非空路径字符串，如 `"downloads"` 或 `"D:/Gelbooru"`。相对路径以配置文件所在目录为基准。 |
| `delay` | `1.0` | 大于等于零的有限数字，如 `0.5`。单位为秒，所有线程共享此请求间隔。`0` 表示不额外设置请求间隔。 |
| `retries` | `3` | 大于等于零的整数，如 `2`。`0` 表示每个请求只尝试一次。 |
| `media_connection` | `"reuse"` | 媒体请求的 HTTP 连接策略。`"reuse"` 复用同一线程中可用的连接，`"fresh"` 每次新建连接，`"close"` 每次新建并发送 `Connection: close`。 |
| `split_large_files` | `false` | 设为 `true` 后，当前页的待下载文件优先获得 worker。若还有空闲 worker，支持范围请求的文件可使用第二个 worker。文件须至少 4 MiB，且剩余至少 2 MiB。两个 worker 共用总并行预算，仍按一个文件计数。 |
| `base_url` | `"https://gelbooru.com"` | HTTP 或 HTTPS 服务基础地址，如 `"http://127.0.0.1:8000"`。地址里不填账号、查询参数或片段。 |
| `user_id` | 未设置 | Gelbooru 账号 ID。可以用正整数 `123456`，也可以用最多 20 位的数字字符串 `"123456"`。 |
| `api_key` | 未设置 | Gelbooru API 密钥，填为带双引号的非空字符串。 |

下面的示例包含全部字段。省略可选字段即可使用默认值，配置不接受 `null`。

```json
{
  "tags": ["landscape", "rating:general"],
  "exclude": ["comic", "animated"],
  "limit": 20,
  "parallel_downloads": 4,
  "output_root": "downloads",
  "delay": 1.0,
  "retries": 3,
  "media_connection": "reuse",
  "split_large_files": false,
  "base_url": "https://gelbooru.com",
  "user_id": 123456,
  "api_key": "REPLACE_WITH_YOUR_API_KEY"
}
```

需要认证时，登录后打开账号设置，找到 **API Access Credentials**。把 `user_id=` 后的数字和 `api_key=` 后的密钥分别填入对应字段。两个字段须成对提供，不使用凭据时一起省略。凭据只发送到官方 API，默认的 `config.json` 已被 Git 忽略。[Gelbooru 账号设置](https://gelbooru.com/index.php?page=account&s=options)

## 下载结果与续跑

交互式终端顶部显示下载计数和合计速度。下方显示 API 查询和各文件当前所处的阶段，包括代理与 DNS、排队、建连、等待响应头及重试等待。原文件开始传输后，该行显示进度条、已接收大小、总大小和下载速度。服务器未提供总大小时显示 `?`。请求结束后，对应行会清除。

默认在 `downloads/` 下按标签组合建立目录，保存原文件 `<帖子 ID>.<扩展名>` 和元数据 `<帖子 ID>.json`。`manifest.json` 记录已完成的帖子、文件大小和 SHA-256，单帖失败原因写入 `errors.jsonl`。

修改 `exclude` 后，原有 `tags` 对应的目录和 manifest 继续用于续跑。排除条件作用于本次搜索，已经下载的文件会保留。

按 `Ctrl+C` 中断后，用同一份配置重新运行。如果帖子已记入 manifest、原文件和元数据都存在且原文件大小吻合，脚本会跳过它。未完成的帖子会重新下载。每次运行都重新计算 `limit` 的新增名额。
