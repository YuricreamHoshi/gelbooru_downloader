# gelbooru_downloader

按标签或帖子 ID 从 Gelbooru 下载原文件和帖子元数据。支持并行下载，中断后可用同一份配置继续。

## 快速开始

需要 Python 3.12 或更高版本，无需安装第三方依赖。首次使用时，在项目目录运行：

```powershell
Copy-Item config.example.json config.json
```

编辑 `config.json`，选择按标签或按帖子 ID 下载。填好后在项目目录运行：

```powershell
python gelbooru_downloader.py
```

脚本默认读取与它同目录的 `config.json`。要切换配置，可运行 `python gelbooru_downloader.py --config path/to/config.json`。

### 按标签下载

下面的配置会搜索同时满足三个查询条件的帖子，排除漫画和动画，最多新增 20 个文件。

```json
{
  "tags": ["landscape", "sky", "rating:general"],
  "exclude": ["comic", "animated"],
  "limit": 20,
  "parallel_downloads": 4
}
```

### 按帖子 ID 下载

从帖子页面的地址里取 `id=` 后面的数字，填入 `ids`。例如，地址以 `index.php?page=post&s=view&id=123456` 结尾时，帖子 ID 是 `123456`。

```json
{
  "ids": [123456, 789012]
}
```

`ids` 非空时启用 ID 模式，`tags` 和 `exclude` 不参与查询。重复 ID 只处理一次。省略 `ids` 或填 `[]` 时按标签下载。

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

## 下载结果与续跑

交互式终端顶部显示下载计数和合计速度。下方每个正在传输的原文件占一行，显示进度条、已接收大小、总大小和下载速度。服务器未提供总大小时显示 `?`。传输结束后，对应行会清除。

两种模式都保存原文件 `<帖子 ID>.<扩展名>` 和元数据 `<帖子 ID>.json`。`manifest.json` 记录已完成的帖子、文件大小和 SHA-256，单帖失败原因写入 `errors.jsonl`。

- **按标签下载**会在 `output_root`（默认 `downloads/`）下按 `tags` 的填写顺序建立目录。三个或更多标签的组合名称过长时使用 `query-<摘要>`，完整标签保存在 manifest 中。修改 `exclude` 后仍用原目录续跑，已下载文件会保留。
- **按 ID 下载**保存到 `<output_root>/by-id/`。增减 ID 后仍可用同一目录续跑，已完成的 ID 在查询前跳过。找不到的 ID 会记入 `errors.jsonl`，后续 ID 继续处理。

按 `Ctrl+C` 中断后，用同一份配置重新运行。如果帖子已记入 manifest、原文件和元数据都存在且原文件大小吻合，脚本会跳过它。未完成的帖子会重新下载。每次运行都重新计算 `limit` 的新增名额。
