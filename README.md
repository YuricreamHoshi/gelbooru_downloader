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

| 字段 | 默认值 | 说明 |
| --- | --- | --- |
| `tags` | 必填 | 一到两个 Gelbooru 标签，每个数组元素填写一个标签。 |
| `limit` | 不限量 | 本次运行最多成功新增的帖子数，须为正整数。跳过和失败的帖子不占名额。 |
| `parallel_downloads` | `1` | 每页最多同时下载的帖子数，须为正整数。设为 `1` 时串行下载。 |
| `output_root` | `downloads` | 下载根目录。相对路径以配置文件所在目录为基准。 |
| `delay` | `1.0` | 两次请求之间的最小间隔，单位为秒，所有下载线程共享。 |
| `retries` | `3` | 每个请求遇到临时错误时的最大重试次数。设为 `0` 可关闭重试。 |
| `base_url` | `https://gelbooru.com` | API 服务地址。 |
| `user_id`、`api_key` | 未设置 | Gelbooru 账号凭据，需要时成对填写。 |

如果 API 拒绝访问，可在配置中加入 `user_id` 和 `api_key`。凭据只发送到官方 API，默认的 `config.json` 已被 Git 忽略。[Gelbooru 账号设置](https://gelbooru.com/index.php?page=account&s=options)

## 下载结果与续跑

默认在 `downloads/` 下按标签组合建立目录，保存原文件 `<帖子 ID>.<扩展名>` 和元数据 `<帖子 ID>.json`。`manifest.json` 记录已完成的帖子、文件大小和 SHA-256，单帖失败原因写入 `errors.jsonl`。

按 `Ctrl+C` 中断后，用同一份配置重新运行。如果帖子已记入 manifest、原文件和元数据都存在且原文件大小吻合，脚本会跳过它。未完成的帖子会重新下载。每次运行都重新计算 `limit` 的新增名额。
