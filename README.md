# gelbooru_downloader

按标签或帖子 ID 下载 Gelbooru 的原文件和帖子元数据。下载完成的帖子会记入本地清单，方便下次接着下载。

## 快速开始

使用 Python 3.12 或更高版本。程序只使用 Python 标准库。下文命令均使用 `python3`（Windows 环境下通常使用 `python` 或 `py`）。

首次使用时，在项目目录打开终端，将 [config.example.json](config.example.json) 复制为本地配置。

```sh
cp config.example.json config.json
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

从帖子链接中复制 `id=` 后面的数字，填入 `ids`。例如，`index.php?page=post&s=view&id=123456` 对应的帖子 ID 是 `123456`。

```json
{
  "ids": [123456, 789012]
}
```

`ids` 非空时启用 ID 模式，`tags` 和 `exclude` 不参与查询。重复 ID 只处理一次。按 ID 下载也可以设置 `limit`、`parallel_downloads` 和下面的下载策略。

### 启动

保存配置后运行下载器。

```sh
python3 gelbooru_downloader.py
```

下载器默认读取脚本旁的 `config.json`，结果保存在该配置所在目录的 `downloads/` 下。要使用另一份配置，将下面的路径替换为你的配置文件路径。

```sh
python3 gelbooru_downloader.py --config "/path/to/gelbooru/landscape.json"
```

## 命令行参数

命令行显式传入的值优先于配置文件，其余字段使用配置值或程序默认值。命令行参数只作用于本次运行。

```sh
python3 gelbooru_downloader.py --tag landscape sky --exclude comic animated --limit 20 --parallel-downloads 4
python3 gelbooru_downloader.py --tag landscape --width 1920 3840 --height 1080 0
python3 gelbooru_downloader.py --id 123456 789012 --output-root ./downloads
```

| 参数 | 对应配置或用途 |
| --- | --- |
| `--tag TAG [TAG ...]` | 替换 `tags`，切换到按标签下载。 |
| `--id ID [ID ...]` | 替换 `ids`，切换到按 ID 下载。 |
| `--exclude TAG [TAG ...]`、`--no-exclude` | 替换或清空 `exclude`。 |
| `--limit N` | 限制本次成功新增的帖子数，`0` 表示不限量。 |
| `--width MIN MAX` | 覆盖 `width` 的整个区间，`--width 0 0` 清除宽度限制。 |
| `--height MIN MAX` | 覆盖 `height` 的整个区间，`--height 0 0` 清除高度限制。 |
| `--parallel-downloads N` | 覆盖 `parallel_downloads`。 |
| `--output-root PATH` | 覆盖 `output_root`，相对路径从当前工作目录解析。 |
| `--delay SECONDS`、`--retries N` | 覆盖 `delay`、`retries`。 |
| `--base-url URL`、`--media-connection MODE` | 覆盖 `base_url`、`media_connection`。 |
| `--split-large-files`、`--no-split-large-files` | 开启或关闭 `split_large_files`。 |
| `--config PATH`、`--help` | 选择配置文件或查看命令行帮助。 |

`--tag`、`--id` 和 `--exclude` 均可重复使用，参数值按输入顺序合并。同一次启动只能选 `--tag` 和 `--id` 中的一个，也只能选 `--exclude` 和 `--no-exclude` 中的一个。账号和 API 密钥从配置文件读取。

脚本旁没有默认配置时，可直接传入 `--tag` 或 `--id`，默认输出到当前目录的 `downloads/`。显式指定的 `--config` 必须存在，其中的相对 `output_root` 以配置文件所在目录为基准。

## 配置

配置文件使用 UTF-8 编码和 JSON 格式。可选字段可直接省略。字段名须与下表一致，字段值须符合对应的类型。

| 字段 | 默认值 | 可用值 |
| --- | --- | --- |
| `tags` | 按标签下载时必填 | 由一个或多个标签或搜索词组成的数组。每项是非空且不含空白的字符串，普通标签需同时匹配。 |
| `ids` | `[]` | 由正整数帖子 ID 组成的数组。省略或填空数组时按标签下载。 |
| `exclude` | `[]` | 要排除的标签或搜索词数组，例如 `["comic", "animated"]`。每项填写单个词，程序会添加前导 `-`。 |
| `limit` | `0` | 非负整数。`0` 表示不限量。正整数限制本次成功新增的帖子数，跳过和失败的帖子不占名额。 |
| `width` | `[0, 0]` | 像素宽度区间 `[最小值, 最大值]`。两项均为非负整数，`0` 表示该边界不限。 |
| `height` | `[0, 0]` | 像素高度区间 `[最小值, 最大值]`。两项均为非负整数，`0` 表示该边界不限。 |
| `parallel_downloads` | `1` | 正整数。设置下载线程总数，`1` 表示逐个下载。 |
| `output_root` | `"downloads"` | 非空目录路径，例如 `"/path/to/gelbooru"`。相对路径以配置文件所在目录为基准。 |
| `delay` | `1.0` | 大于等于 0 的有限数字，单位为秒。`0` 取消常规请求间隔。 |
| `retries` | `3` | 非负整数。每个请求最多重试的次数，初次尝试另计。`0` 表示只尝试一次。 |
| `media_connection` | `"reuse"` | 媒体连接方式，可选 `"reuse"`、`"fresh"` 或 `"close"`。 |
| `split_large_files` | `false` | 布尔值。设为 `true` 后允许符合条件的大文件使用第二个下载线程。 |
| `base_url` | `"https://gelbooru.com"` | HTTP 或 HTTPS 服务的基础地址，例如 `"http://127.0.0.1:8000"`。使用不含账号、查询参数或片段的地址。 |
| `user_id` | 未设置 | Gelbooru 账号 ID。接受正整数或由 1 至 20 位数字组成、值大于 0 的字符串。 |
| `api_key` | 未设置 | Gelbooru API 密钥。所有字符须可打印，且至少有一个非空白字符。 |

### 像素尺寸过滤

尺寸过滤仅用于按标签下载。帖子必须满足所有已设的边界，等于边界也符合条件。被限制的维度缺失、无效或超出范围时，该帖计入 `skipped`，程序继续翻页补足 `limit`。进度总数仍采用服务端返回的标签搜索总数。

同一维度同时设有上下限时，最小值必须小于或等于最大值。例如 `"height": [1080, 0]` 只要求高度至少为 1080 像素。

### API 凭据

如果 API 要求认证，登录 Gelbooru 后在 **API Access Credentials** 找到账号 ID 和 API 密钥，将它们分别填入 `user_id` 和 `api_key`。这两个字段须成对填写或一并省略。程序只把这些凭据发送到官方 API。根目录的 `config.json` 已被 Git 忽略。[Gelbooru 账号设置](https://gelbooru.com/index.php?page=account&s=options)

下面是一份完整配置。使用前请将示例账号 ID 和密钥占位符替换为自己的值。

```json
{
  "tags": ["landscape", "sky", "rating:general"],
  "exclude": ["comic", "animated"],
  "ids": [],
  "limit": 20,
  "width": [1920, 3840],
  "height": [1080, 0],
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

**并行数和请求间隔。** `parallel_downloads` 限制同时工作的线程数，按 ID 查找和媒体传输共用这组线程。API、原文件和分块请求还共用 `delay` 指定的发起间隔。例如，并行数为 4、间隔为 1 秒时，已经开始的传输可以重叠，但新请求仍会间隔至少 1 秒发起。

**媒体连接。** 默认的 `reuse` 会复用同一线程中仍可使用的连接，减少重复建连。`fresh` 为每次媒体请求新建连接。`close` 也每次新建连接，并发送 `Connection: close`。三种设置只影响媒体请求，整批耗时也取决于代理、网络和文件传输速度。

**大文件分块。** 设为 `"split_large_files": true` 且 `parallel_downloads` 至少为 2 时，程序才会尝试分块。待处理的帖子优先获得线程。还有空闲线程时，程序会检查文件是否至少为 4 MiB、剩余是否至少为 2 MiB，以及传输观察至少 2 秒后是否预计还需 8 秒以上，或近期没有收到数据。服务端的字节范围响应通过校验后，第二个线程才会接手文件尾部。无法分块时，程序可继续用单线程传输。分块合并后只占一个 `limit` 名额。

## 下载结果与续跑

交互式终端会显示下载计数和合计速度。支持多行显示的终端还会列出 API 查询和各文件的当前阶段，例如排队、建连和等待重试。开始传输后，文件行显示进度条、已接收大小和速度。总大小未知时显示 `?`，传输结束后对应行会清除。

按标签下载时，程序在 `output_root` 下按 `tags` 的顺序建立子目录。三个或更多标签的组合名称过长时使用 `query-<摘要>`，完整标签仍保存在清单中。按 ID 下载的结果统一保存在 `<output_root>/by-id/`。目录内包含以下文件。

- `<帖子 ID>.<扩展名>` 是下载到本地的原文件。
- `<帖子 ID>.json` 保存该帖的标签、评分、尺寸和原文件 URL 等元数据。
- `manifest.json` 记录已完成的帖子、对应文件、字节数和 SHA-256。
- `errors.jsonl` 在有单帖失败时记录帖子 ID 和失败原因，每行一条。

按 `Ctrl+C` 中断后，用同一份配置重新运行即可续跑。程序会跳过已记入清单、原文件和元数据均存在且原文件大小与记录一致的帖子。未完成的帖子会重新下载，`limit` 的新增名额也会重新计算。

调整 `exclude` 或尺寸边界后可在原目录续跑，之前下载的文件仍会保留。增减 `ids` 后可继续使用 `by-id/`，已完成的 ID 在查询前跳过。找不到的 ID 会记入 `errors.jsonl`，其余 ID 继续处理。切换 API 地址时请使用新的 `output_root`，因为清单会核对原 API 地址。

## 按 tag 或 ID 清理本地文件

清理分为两步：`delete` 将原文件及对应 JSON 移入当前目录的 `.trash/` 子文件夹；`purge` 才永久删除暂存的文件。可以多次执行 `delete` 清理不同标签或帖子 ID，已经暂存的帖子会跳过。

指定包含 `manifest.json` 的单个下载结果目录，例如 `downloads/landscape` 或 `downloads/by-id`，不要指定它们的父目录 `downloads`。命令只处理清单内的帖子，不递归普通子目录，也不处理未记入清单的文件。

```sh
# 先预览，文件和清单均不会改变
python3 gelbooru_downloader.py delete --directory "./downloads/landscape" --tag comic animated --dry-run

# 第一次：移入 .trash
python3 gelbooru_downloader.py delete --directory "./downloads/landscape" --tag comic animated

# 第二次：预览并永久删除 .trash 中匹配的帖子
python3 gelbooru_downloader.py purge --directory "./downloads/landscape" --tag comic animated --dry-run
python3 gelbooru_downloader.py purge --directory "./downloads/landscape" --tag comic animated
```

也可以按帖子 ID 选择要删除的文件，两个阶段均支持多个 ID 和 `--dry-run`：

```sh
python3 gelbooru_downloader.py delete --directory "./downloads/by-id" --id 123456 789012 --dry-run
python3 gelbooru_downloader.py delete --directory "./downloads/by-id" --id 123456 789012
python3 gelbooru_downloader.py purge --directory "./downloads/by-id" --id 123456 789012 --dry-run
python3 gelbooru_downloader.py purge --directory "./downloads/by-id" --id 123456 789012
```

每次必须选择 `--tag` 或 `--id` 中的一个，不能混用。`--id` 接受正整数，也可以重复使用，例如 `--id 123456 --id 789012`；重复 ID 只处理一次。按 ID 清理只检查所选帖子，清单中不存在的 ID 会显示提示并计入 `skipped`，不会根据同名文件直接删除。首次逻辑删除仍会校验对应 JSON 和原文件。按 ID 清理适用于任意下载结果目录，不限于 `by-id/`。两个阶段可以采用不同的选择方式，例如先按 tag 暂存，再按 ID 永久删除其中几个帖子。

`--directory` 的相对路径从当前工作目录解析。`--tag` 可以重复使用，例如 `--tag comic --tag animated`。多个 tag 按“任意一个匹配”处理，使用帖子 JSON 的 `tags` 字段，区分大小写并匹配完整标签：`comic` 不匹配 `comic_strip`。不根据文件名、目录名或 `query_tags` 判断，也不解释通配符、排除词或 `rating:general` 等搜索表达式。永久删除和中断后的重试使用首次逻辑删除时保存的标签快照。

两个命令完全离线，不读取 `config.json`，不需要 API 凭据。`purge` 只操作 `.trash` 内已记录的帖子，根目录中的正常文件不会被永久删除。命令显示每个匹配帖子的操作，并按帖子统计 `matched`、`moved`、`purged`、`skipped` 和 `failed`；预览时 `moved` 和 `purged` 均为零。存在失败时退出码为 `1`，其余可处理的帖子继续执行。

清单会保留删除记录，因此无论逻辑删除还是永久删除，在同一目录按标签或 ID 续跑都会跳过这些帖子，避免自动下载回来。删除记录仅作用于当前目录；需要恢复暂存文件时使用下面的 `restore` 命令。

中断或文件权限错误后，可以重新执行相同命令继续。若提示逻辑删除未完成，先重试 `delete`，再运行 `purge`。程序会校验文件大小及 SHA-256，拒绝覆盖同名目标、操作越界路径或跟随暂存目录及文件的链接；文件被手动修改或清单损坏时会报错。**同一目录中的下载和清理命令必须串行运行**，不支持多个进程同时修改清单。

## 恢复暂存文件

`restore` 将 `.trash/` 中的原文件和对应 JSON 移回下载结果目录，保持名称和内容。恢复成功后清除该帖的删除标记，保留原下载记录；之后按普通已下载帖子处理，下载器会跳过完整文件，也可以再次删除该帖。

```sh
# 按 ID 预览并恢复；重复 ID 只处理一次
python3 gelbooru_downloader.py restore --directory "./downloads/by-id" --id 123456 789012 --dry-run
python3 gelbooru_downloader.py restore --directory "./downloads/by-id" --id 123456 789012

# 按删除时保存的标签恢复，任意一个完整标签匹配即可
python3 gelbooru_downloader.py restore --directory "./downloads/landscape" --tag comic animated

# 预览并恢复该目录内所有可恢复的帖子
python3 gelbooru_downloader.py restore --directory "./downloads/landscape" --all --dry-run
python3 gelbooru_downloader.py restore --directory "./downloads/landscape" --all
```

每次必须选择 `--tag`、`--id`、`--all` 中的一个，不能混用。`--all` 只用于 `restore`；所有选择方式均支持 `--dry-run`，预览不修改文件或清单。恢复仅处理指定目录清单中的帖子，不递归普通子目录，不操作未记录的文件，完全离线且不读取下载配置。

逻辑删除中断后，即使原文件和 JSON 分别位于根目录与 `.trash`，也可以直接恢复。永久删除中断的帖子只有两个文件都仍完整时才能恢复。已经永久删除的帖子会提示无法恢复、计入 `skipped`，并保留删除记录，不会解除下载限制或重新下载。未删除、已恢复或清单中不存在的指定 ID 也会跳过。

恢复前会检查两个文件的大小和 SHA-256。同一文件在根目录和 `.trash` 同时存在时，即使内容相同也按冲突处理，不覆盖任何一份。缺失文件、内容不符、越界路径、符号链接、目录联接和权限错误会报错，其余帖子继续处理。

恢复中断后重新执行 `restore` 即可继续；在完成之前，下载器仍跳过该帖，`delete` 和 `purge` 会提示先完成恢复。命令按帖子统计 `matched`、`restored`、`skipped` 和 `failed`，预览时 `restored` 为零，有失败时退出码为 `1`。**同一目录中的下载、删除和恢复必须串行运行。**

## 常见问题

| 现象 | 处理办法 |
| --- | --- |
| 出现 `Config error` | 检查读取的是哪份配置。若报错给出行号和列号，先修正该处的 JSON 语法，再对照配置表核对字段和值的类型。 |
| API 返回 `401` 或 `403` | 核对 `user_id` 和 `api_key` 是否成对填写、是否取自同一账号，以及 `base_url` 是否指向预期的服务。 |
| 持续收到 `HTTP 429` | 这是服务器限流。程序会暂停后续请求，按服务器提供的 `Retry-After` 或自身退避时间等待。重试耗尽后本次运行会停止。稍后再运行，反复遇到限流时可调大 `delay`。 |
| 并行数调高后仍在排队 | 查看 `delay` 和终端显示的请求阶段。并行数决定可同时处理的任务数，新请求仍受全局间隔和限流等待约束。 |
| 有帖子下载失败 | 查看对应下载目录下的 `errors.jsonl`。处理问题后重新运行，程序会跳过已完成的帖子。 |
