# gelbooru_downloader

按标签或帖子 ID 从 Gelbooru 下载原文件和帖子元数据。支持并行下载，中断后可用同一份配置继续。

## 快速开始

需要 Python 3.12 或更高版本，无需安装第三方依赖。首次使用时，在项目目录运行：

```powershell
Copy-Item config.example.json config.json
```

编辑 `config.json`。例如，最多新增 20 个帖子，同时下载最多 4 个：

```json
{
  "tags": ["landscape", "sky", "rating:general"],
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
| `tags` | 按标签下载时必填 | 包含一个或多个查询词的数组，如 `["landscape", "sky", "rating:general"]`。程序按填写顺序提交查询，普通标签需同时匹配。每项填写一个不含空白的查询词。 |
| `ids` | `[]` | 帖子 ID 数组，如 `[123456, 789012]`。每项为正整数，重复 ID 按首次出现的顺序去重。非空时启用 ID 模式。 |
| `exclude` | `[]` | 要排除的 Gelbooru 标签或搜索元标签，如 `["comic", "animated"]`。每项填写一个不含空白的查询词，由程序添加前导 `-`。匹配任一排除项的帖子会从搜索结果中去掉。 |
| `limit` | `0`（不限量） | 非负整数。设为 `0` 或省略时不限量。正整数（如 `20`）表示本次最多成功新增的帖子数，跳过和失败的帖子不占名额。 |
| `parallel_downloads` | `1` | 正整数。`1` 表示串行，`4` 表示最多同时处理四个帖子。 |
| `output_root` | `"downloads"` | 非空路径字符串，如 `"downloads"` 或 `"D:/Gelbooru"`。相对路径以配置文件所在目录为基准。 |
| `delay` | `1.0` | 大于等于零的有限数字，如 `0.5`。单位为秒，所有线程共享此请求间隔。`0` 表示不额外设置请求间隔。 |
| `retries` | `3` | 大于等于零的整数，如 `2`。`0` 表示每个请求只尝试一次。 |
| `base_url` | `"https://gelbooru.com"` | HTTP 或 HTTPS 服务基础地址，如 `"http://127.0.0.1:8000"`。地址里不填账号、查询参数或片段。 |
| `user_id` | 未设置 | Gelbooru 账号 ID。可以用正整数 `123456`，也可以用最多 20 位的数字字符串 `"123456"`。 |
| `api_key` | 未设置 | Gelbooru API 密钥，填为带双引号的非空字符串。 |

下面的示例包含全部字段。省略可选字段即可使用默认值，配置不接受 `null`。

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
  "base_url": "https://gelbooru.com",
  "user_id": 123456,
  "api_key": "REPLACE_WITH_YOUR_API_KEY"
}
```

需要认证时，登录后打开账号设置，找到 **API Access Credentials**。把 `user_id=` 后的数字和 `api_key=` 后的密钥分别填入对应字段。两个字段须成对提供，不使用凭据时一起省略。凭据只发送到官方 API，默认的 `config.json` 已被 Git 忽略。[Gelbooru 账号设置](https://gelbooru.com/index.php?page=account&s=options)

## 按帖子 ID 下载

```json
{
  "ids": [123456, 789012]
}
```

将示例 ID 换成要下载的帖子 ID。`ids` 非空时，程序按 ID 逐个查询，忽略 `tags` 和 `exclude`。文件保存在 `<output_root>/by-id/`。增减 ID 后可以用同一个目录续跑，已完成的 ID 在查询前跳过。找不到的帖子记入 `errors.jsonl`，后续 ID 继续处理。

## 下载结果与续跑

交互式终端顶部显示下载计数和合计速度。下方每个正在传输的原文件占一行，显示进度条、已接收大小、总大小和下载速度。服务器未提供总大小时显示 `?`。传输结束后，对应行会清除。

默认在 `downloads/` 下按标签组合建立目录，保存原文件 `<帖子 ID>.<扩展名>` 和元数据 `<帖子 ID>.json`。`manifest.json` 记录已完成的帖子、文件大小和 SHA-256，单帖失败原因写入 `errors.jsonl`。

目录名按 `tags` 的填写顺序生成。三个或更多标签的组合名称过长时，目录名会缩短为 `query-<摘要>`，完整标签仍可在 manifest 中查看。

修改 `exclude` 后，原有 `tags` 对应的目录和 manifest 继续用于续跑。排除条件作用于本次搜索，已经下载的文件会保留。

按 `Ctrl+C` 中断后，用同一份配置重新运行。如果帖子已记入 manifest、原文件和元数据都存在且原文件大小吻合，脚本会跳过它。未完成的帖子会重新下载。每次运行都重新计算 `limit` 的新增名额。
