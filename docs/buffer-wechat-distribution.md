# 微信文章海外分发

`buffer-wechat-distribution.yml` 在主分支微信生产、补交任务成功后检查排期。每天北京时间 04:37、10:37、16:37、22:37 还有独立的补位检查，覆盖周末、暂无新稿和站点发布滞后的情况。GitHub 调度可能延迟。手动运行默认只预览，勾选 `publish` 才会写入 Buffer。

## 文章与排期

- 从近期 7 个北京时间自然日的中文微信公开归档选文，按日期、主题和机构轮换。发布前检查正式地址、正文和引用哈希。页面尚未上线的稿件留待后续检查。
- X 取标题和完整首句，按中文双权重计算篇幅。LinkedIn 取约 2 至 3 段。YouTube Shorts 使用原文要点、竖屏中文字幕和原创配乐，尝试普通话合成，语音失败时保留字幕与音乐。三端均附中文文章地址。
- 一次只排未来 24 小时。X 每隔 144 分钟、LinkedIn 每隔 288 分钟，约为每天 10、5 条。库存不足两天时放慢频率。每个频道最多保留 10 条待发内容，手动排期也计入。
- YouTube Shorts 每天最多一条，相邻两条至少间隔 24 小时。已发送视频按实际发送时间顺延至下一个可用整分钟，已排期、发送中和待审批的视频按预约时间占位。已有视频逾期仍未确认结果或没有预约时间时，先等状态更新，避免跨过北京时间零点重复补发。
- 同一频道按 Buffer 排期、审批队列和近期发送记录去重，匹配文章地址、同源研报的旧地址和首行标题。不同频道可以各发一次。请勿删除用于去重的历史记录。失败稿件也参与去重，自动化不覆盖人工编辑。
- YouTube 到点发布失败后，补位仍按该次尝试的时间计算间隔和滚动 24 小时窗口，避免短时间内连续提交新视频。失败记录仍会触发告警。
- 写入超时后先回读，下一轮重新核对缺口。摘要区分已排期、近 24 小时已发送和失败。异常会使任务标红。单一频道暂停或失联时其余频道仍可补位。

## 维护

1. 保持 Actions 变量 `PORTAL_AUTOMATION_ENABLED` 和 `BUFFER_DISTRIBUTION_ENABLED` 为 `true`。只暂停新增海外帖子时，将后者设为 `false`。已进入 Buffer 的帖子仍会按时发布。
2. `BUFFER_API_KEY` 和 `BUFFER_CHANNELS_JSON` 使用仓库 Actions Secrets。后者为包含 `organizationId`、`twitter`、`linkedin`、`youtube` 四个 ID 的对象。更换频道时必须重新确认映射。授权需能读取频道与帖子、创建帖子和上传视频。
3. 轮换密钥时同步更新变量 `BUFFER_API_KEY_EXPIRES_AT`，格式为北京时间 YYYY-MM-DD。`buffer-key-expiry-monitor.yml` 每日北京时间 09:17 检查，沿用运维邮件。提前 14 天、提前 3 天和到期分别触发，同阶段 168 小时内去重。日期缺失或格式不正确时也会提醒。关闭海外分发不影响该检查。
4. 更换密钥后先手动预览，确认三个绑定频道可用。需要立即补位时再手动运行并勾选发布。无需重新上传微信草稿。

[排期容量](https://support.buffer.com/articles/how-many-posts-can-i-schedule-in-advance-Kmy2IEecqm) · [各平台的 24 小时限制](https://support.buffer.com/en-us/articles/daily-posting-limits-kJ0JtpsdvD) · [API 调用额度](https://developers.buffer.com/guides/api-limits.html) · [视频直传](https://developers.buffer.com/guides/hosting-media.html)
