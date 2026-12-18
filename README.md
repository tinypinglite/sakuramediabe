# SakuraMediaBE

简体中文 | [English](./README.en.md)

SakuraMediaBE 是 SakuraMedia 的服务端项目，负责提供媒体库管理、影片元数据、下载任务、视频缩略图生成、精彩时刻标记、以图搜图、播放访问等后端能力。 前端项目仓库在 [sakuramedia](https://github.com/tinypinglite/sakuramedia)

项目当前基于 Python 3.10、FastAPI、Peewee、Pydantic 2 和 APScheduler 构建，代码结构按 `api -> service -> model` 分层组织，面向单账号场景运行。

## 插件开发

插件开发者可以在 [`plugin-sdk/`](./plugin-sdk/README.md) 找到可运行示例、manifest JSON Schema 和类型存根；完整契约见[插件开发文档](https://tinypinglite.github.io/sakuramedia/zh-CN/guide/plugin-development)。

## 匿名遥测

为了帮助开发者了解版本分布、运行环境、扫描匹配状态统计以及各个插件和功能的使用情况，以便更有针对性地进行后续开发与优化，SakuraMediaBE 默认开启了匿名遥测服务。

### 关闭遥测

将环境变量 `SAKURAMEDIA_TELEMETRY_ENABLED` 设置为 `false` 并重启服务即可完全关闭.

```yaml
environment:
  - SAKURAMEDIA_TELEMETRY_ENABLED=false
```

## 致谢

番号解析的实现与回归测试参考了以下开源项目，在此表示感谢：[JavSP](https://github.com/Yuukiy/JavSP)、[JavBoss](https://github.com/Solr159/JavBoss)、[Emby.Plugins.JavScraper](https://github.com/JavScraper/Emby.Plugins.JavScraper)、[JAVOneStop](https://github.com/ddd354/JAVOneStop)、[metatube-sdk-go](https://github.com/metatube-community/metatube-sdk-go)、[Movie_Data_Capture](https://github.com/mvdctop/Movie_Data_Capture)、[mdcz](https://github.com/ShotHeadman/mdcz)、[javinizer-go](https://github.com/javinizer/javinizer-go)。

## 风险声明

* 本项目仅用于技术交流
* 不提供任何影片资源以及资源下载链接等.
* 用户使用本工具产生的一切后果由使用者自行承担，和作者无关.
* 用户在使用本软件前，请用户了解并遵守当地法律法规，如果本软件使用过程中存在违反当地法律法规的行为，请勿使用该软件.
* 禁止将本软件用于商业用途
* 若用户不同意上述条款任意一条，请勿使用本软件

如有侵权，请邮箱联系 tinyping@protonmail.com

## License

本项目采用 [PolyForm Noncommercial License 1.0.0](./LICENSE)，仅允许非商业用途。

Copyright (C) 2026 tinypinglite
