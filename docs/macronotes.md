# MacroNotes 每日音频

[GitHub Actions](https://github.com/yt-feng/rpt_edit/actions/workflows/macronotes-daily.yml) 按北京时间 04:13 生成，06:43 检查缺件。定时任务可能延迟。手动点击 Run workflow 可以补当日，已有附件会跳过。仓库变量 `MACRONOTES_PAUSED=true` 只暂停这条生产线。

- 和 Buffer 共用 `buffer_articles`。只用近 7 个自然日已经公开且通过页面、正文和引用校验的文章。首集单独编写，后续为主题筛选后的中文导读节选。保留研究机构、日期和来源地址。没有合适的素材时任务报错，不把旧集当新集。
- [Kokoro 中文模型](https://huggingface.co/hexgrad/Kokoro-82M-v1.1-zh) 用同一个音色离线生成。将成品 MP3 逐句交给 Zipformer 转写，比对发音、文本和数字。失败先调语速重做相应句子，整集未通过则换题，每次运行最多尝试三篇。转写检查不能代替事实核对。
- 每个附件包括 `episode.mp3`、`shownotes.txt`、`transcript.txt` 和 `episode.json`。元数据内有出处、音频 SHA-256、时长、响度和逐句检查。附件在公开仓库保留 14 天。近 9 天的产物名称用来判断同一天和同一研报有无重复，不要提前清除。
- 在工作流的 Artifacts 下载当日的 `macronotes-YYYYMMDD-...`，或用 GitHub CLI 读取。上传平台前核对标题、来源、同日草稿和排期，标注 AI 合成语音。平台返回的单集编号、公开地址与可播放状态分别核对。
- 工作流只读 GitHub，不调用 Buffer、Substack 和小宇宙写入接口，不使用订阅者名单、浏览器会话或第三方付费语音服务。
