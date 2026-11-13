# gelbooru_downloader

按标签或帖子 ID 下载 Gelbooru 的原文件和帖子元数据。下载完成的帖子会记入本地清单，方便下次接着下载。

## 快速开始

使用 Python 3.12 或更高版本。程序只使用 Python 标准库。

首次使用时，在项目目录打开 PowerShell，将 [config.example.json](config.example.json) 复制为本地配置。

```powershell
Copy-Item config.example.json config.json
```

选择下面一种方式填写 `config.json`。

### 按标签下载

这个例子搜索同时带有 `landscape` 和 `sky` 标签的全年龄帖子，排除漫画和动画。本次最多新增 20 个帖子，最多使用 4 个下载线程。

```json
{
  "tags": ["landscape", "sky", "rating:general"],
  "exclude": ["comic", "animated"],
  "limit": 20,
  "parallel_downloads": 4
}
```

### 按帖子 ID 下载

从帖子链接中复制 `id=` 后面的数字，填入 `ids`。

```json
{
  "ids": [123456, 789012]
}
```

`ids` 非空时启用 ID 模式，`tags` 和 `exclude` 不参与查询。重复 ID 只处理一次。

### 启动

保存配置后运行下载器。

```powershell
python gelbooru_downloader.py
```

下载器默认读取脚本旁的 `config.json`，结果保存在该配置所在目录的 `downloads/` 下。要使用另一份配置，将下面的路径替换为你的配置文件路径。

```powershell
python gelbooru_downloader.py --config "D:/Gelbooru/landscape.json"
```

## 配置

配置文件使用 UTF-8 编码和 JSON 格式。可选字段可直接省略。字段名须与下表一致，字段值须符合对应的类型。

| 字段 | 默认值 | 可用值 |
| --- | --- | --- |
| `tags` | 按标签下载时必填 | 由一个或多个标签或搜索词组成的数组。每项是非空且不含空白的字符串，普通标签需同时匹配。 |
| `ids` | `[]` | 由正整数帖子 ID 组成的数组。省略或填空数组时按标签下载。 |
| `exclude` | `[]` | 要排除的标签或搜索词数组，例如 `["comic", "animated"]`。每项填写单个词，程序会添加前导 `-`。 |
| `limit` | `0` | 非负整数。`0` 表示不限量。正整数限制本次成功新增的帖子数，跳过和失败的帖子不占名额。 |
| `parallel_downloads` | `1` | 正整数。设置下载线程总数，`1` 表示逐个下载。 |
| `output_root` | `"downloads"` | 非空目录路径，例如 `"D:/Gelbooru"`。相对路径以配置文件所在目录为基准。 |
| `delay` | `1.0` | 大于等于 0 的有限数字，单位为秒。`0` 取消常规请求间隔。 |
| `retries` | `3` | 非负整数。每个请求最多重试的次数，初次尝试另计。`0` 表示只尝试一次。 |
| `media_connection` | `"reuse"` | 媒体连接方式，可选 `"reuse"`、`"fresh"` 或 `"close"`。 |
| `split_large_files` | `false` | 布尔值。设为 `true` 后允许符合条件的大文件使用第二个下载线程。 |
| `base_url` | `"https://gelbooru.com"` | HTTP 或 HTTPS 服务的基础地址，例如 `"http://127.0.0.1:8000"`。使用不含账号、查询参数或片段的地址。 |
| `user_id` | 未设置 | Gelbooru 账号 ID。接受正整数或由 1 至 20 位数字组成、值大于 0 的字符串。 |
| `api_key` | 未设置 | Gelbooru API 密钥。所有字符须可打印，且至少有一个非空白字符。 |

### API 凭据

如果 API 要求认证，登录 Gelbooru 后在 **API Access Credentials** 找到账号 ID 和 API 密钥，将它们分别填入 `user_id` 和 `api_key`。这两个字段须成对填写或一并省略。程序只把这些凭据发送到官方 API。根目录的 `config.json` 已被 Git 忽略。[Gelbooru 账号设置](https://gelbooru.com/index.php?page=account&s=options)

下面是一份完整配置。使用前请将示例账号 ID 和密钥占位符替换为自己的值。

```json
{
  "tags": ["landscape", "sky", "rating:general"],
  "exclude": ["comic", "animated"],
  "ids": [],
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

## 下载策略

**并行数和请求间隔。** `parallel_downloads` 决定有多少个下载线程可以同时工作。`delay` 决定两次请求获得发送许可之间的最短间隔，API、原文件和分块请求都共用这个间隔。已经开始的文件传输可以同时进行。程序从已就绪的请求里选择最早入队的一个。正在等待重试的请求在等待结束后才算就绪。

**媒体连接。** 默认的 `reuse` 会复用同一线程中仍可使用的连接，减少重复建连。`fresh` 为每次媒体请求新建连接。`close` 也每次新建连接，并发送 `Connection: close`。三种设置只影响媒体请求，整批耗时也取决于代理、网络和文件传输速度。

**大文件分块。** `split_large_files` 默认关闭。开启后，待处理的帖子优先获得下载线程。有空闲线程时，文件至少为 4 MiB、剩余至少为 2 MiB，且原下载已观察至少 2 秒、估计还需至少 8 秒，程序才会考虑分块。只有服务端的字节范围响应通过校验，第二个线程才会接手文件尾部。每个文件最多使用两个线程，按 ID 查找也共用 `parallel_downloads` 的额度。分块合并后计为一个下载成功的帖子。

## 下载结果与续跑

交互式终端会显示下载计数和合计速度。支持多行显示的终端还会列出 API 查询和各文件的当前阶段，例如排队、建连和等待重试。开始传输后，文件行显示进度条、已接收大小和速度。总大小未知时显示 `?`。

按标签下载时，程序在 `output_root` 下按 `tags` 的顺序建立子目录。三个或更多标签的组合名称过长时使用 `query-<摘要>`，完整标签仍保存在清单中。按 ID 下载的结果统一保存在 `<output_root>/by-id/`。目录内包含以下文件。

- `<帖子 ID>.<扩展名>` 是下载到本地的原文件。
- `<帖子 ID>.json` 保存该帖的标签、评分、尺寸和原文件 URL 等元数据。
- `manifest.json` 记录已完成的帖子、对应文件、字节数和 SHA-256。
- `errors.jsonl` 在有单帖失败时记录帖子 ID 和失败原因，每行一条。

按 `Ctrl+C` 中断后，用同一份配置重新运行即可续跑。程序会跳过已记入清单、原文件和元数据均存在且原文件大小与记录一致的帖子。未完成的帖子会重新下载，`limit` 的新增名额也会重新计算。

调整 `exclude` 只影响下一次搜索，之前下载的文件仍保存在原目录。增减 `ids` 后可继续使用 `by-id/`，已完成的 ID 在查询前跳过。找不到的 ID 会记入 `errors.jsonl`，其余 ID 继续处理。切换 API 地址时请使用新的 `output_root`，因为清单会核对原 API 地址。

## 常见问题

| 现象 | 处理办法 |
| --- | --- |
| 出现 `Config error` | 检查读取的是哪份配置。若报错给出行号和列号，先修正该处的 JSON 语法，再对照配置表核对字段和值的类型。 |
| API 返回 `401` 或 `403` | 核对 `user_id` 和 `api_key` 是否成对填写、是否取自同一账号，以及 `base_url` 是否指向预期的服务。 |
| 持续收到 `HTTP 429` | 这是服务器限流。程序会暂停后续请求，按服务器提供的 `Retry-After` 或自身退避时间等待。重试耗尽后本次运行会停止。稍后再运行，反复遇到限流时可调大 `delay`。 |
| 有帖子下载失败 | 查看对应下载目录下的 `errors.jsonl`。处理问题后重新运行，程序会跳过已完成的帖子。 |
