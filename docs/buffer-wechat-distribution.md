# 微信文章海外分发

`buffer-wechat-distribution.yml` 在主分支微信生产、补交任务成功后检查排期。每天北京时间 04:37、10:37、16:37、22:37 还有独立的补位检查，覆盖周末、暂无新稿和站点发布滞后的情况。GitHub 调度可能延迟。手动运行默认只预览，勾选 `publish` 才会写入 Buffer。

## 文章与排期

- 从近期 7 个北京时间自然日的中文微信公开归档选文，按日期、主题和机构轮换。发布前检查正式地址、正文和引用哈希。页面尚未上线的稿件留待后续检查。
- 署名采用「KC 桌面」。从公开标题的机构栏匹配规范名称，遇到报告文件名或页脚中可识别的机构冲突时跳过。机构不明时保留原题和通用「研报解读」。正文中被分析的公司不作为研报机构。
- 标题或首句含「我们」的稿件留待编辑核对说话人。发现数字口径冲突时可将具体版本加入 `REVIEW_SLUGS`。修订正文产生新版本后可以重新参与筛选。仅作用于 Buffer 新增排期。
- X 在 280 加权字符内放主题、完整事实句与链接。放不下时去掉标题，保留完整句和机构署名。LinkedIn 以机构研报解读和主题开头，最多保留三段原文。两个渠道的文章直链增加 utm_source=twitter 或 linkedin、utm_medium=social 和 utm_campaign=buffer。站内验证仍使用干净的正文网址。
- YouTube Shorts 的标题先写主题，再标注机构研报解读与 KC 桌面。简介从原文事实起笔，保留干净的文章网址。[Shorts 简介网址不可点击](https://support.google.com/youtube/answer/13748639)，片尾另显示[官网域名](https://kcdesk.com/)。竖屏中文字幕与普通话合成仍使用原稿，语音失败时保留字幕与原创配乐。
- 一次只排未来 24 小时。X 每隔 144 分钟、LinkedIn 每隔 288 分钟，约为每天 10、5 条。库存不足两天时放慢频率。每个频道最多保留 10 条待发内容，手动排期也计入。
- YouTube Shorts 每天最多一条，相邻两条至少间隔 24 小时。已发送视频按实际发送时间顺延至下一个可用整分钟，已排期、发送中和待审批的视频按预约时间占位。已有视频逾期仍未确认结果或没有预约时间时，先等状态更新，避免跨过北京时间零点重复补发。
- 同一频道按 Buffer 排期、审批队列和近期发送记录去重，匹配文章地址、同源研报的旧地址和首行标题。不同频道可以各发一次。请勿删除用于去重的历史记录。失败稿件也参与去重，自动化不覆盖人工编辑。
- YouTube 到点发布失败后，补位仍按该次尝试的时间计算间隔和滚动 24 小时窗口，避免短时间内连续提交新视频。
- 写入超时后先回读，下一轮重新核对缺口。频道不可用、创建失败、回读不符等本轮故障仍会标红。单一频道暂停或失联时其余频道仍可补位。
- 近 24 小时内的发布失败逐条列入摘要。自动补位首次看到某次失败时标红，后续仅记录。Actions 缓存只存频道、帖子和尝试时间的组合摘要值，缓存丢失可能再次提醒。预览默认不消耗提醒。已人工核对的单条旧错误可在预览的 `acknowledge` 栏填 `频道@YYYY-MM-DDTHH:MM`（北京时间），只在唯一匹配时记录。此选项与 `publish` 互斥，既不重发也不删除帖子。

## 维护

1. 保持 Actions 变量 `PORTAL_AUTOMATION_ENABLED` 和 `BUFFER_DISTRIBUTION_ENABLED` 为 `true`。只暂停新增海外帖子时，将后者设为 `false`。已进入 Buffer 的帖子仍会按时发布。
2. `BUFFER_API_KEY` 和 `BUFFER_CHANNELS_JSON` 使用仓库 Actions Secrets。后者为包含 `organizationId`、`twitter`、`linkedin`、`youtube` 四个 ID 的对象。更换频道时必须重新确认映射。授权需能读取频道与帖子、创建帖子和上传视频。
3. 轮换密钥时同步更新变量 `BUFFER_API_KEY_EXPIRES_AT`，格式为北京时间 YYYY-MM-DD。`buffer-key-expiry-monitor.yml` 每日北京时间 09:17 检查，沿用运维邮件。提前 14 天、提前 3 天和到期分别触发，同阶段 168 小时内去重。日期缺失或格式不正确时也会提醒。关闭海外分发不影响该检查。
4. 更换密钥后先手动预览，确认三个绑定频道可用。需要立即补位时再手动运行并勾选发布。无需重新上传微信草稿。

[排期容量](https://support.buffer.com/articles/how-many-posts-can-i-schedule-in-advance-Kmy2IEecqm) · [各平台的 24 小时限制](https://support.buffer.com/en-us/articles/daily-posting-limits-kJ0JtpsdvD) · [API 调用额度](https://developers.buffer.com/guides/api-limits.html) · [视频直传](https://developers.buffer.com/guides/hosting-media.html)
