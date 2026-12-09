# 微信研报解读审阅流程

本分支只提供手动审阅。工作流为 WeChat pipeline regression，选择本分支并勾选 check_live_kc_commentary。每次只处理一份报告，交付加密审阅包。无需微信凭据。日常流程没有切换到这里。

## 编辑顺序

1. 按 [写作规程](../prompts/reading_longform_sop.md) 找三种值得点开的题材。先决定开篇直接给出的结论和读者看完后还会去找的那一处原始比较。标题使用机构常用中文名。比较三个不同选题，记录每个题目靠什么吸引点击、导语如何兑现。正文只展示一个标题。
2. 普通稿从 MinerU 正文、图注和图片对应关系筛选图表，DeepSeek 再看原图。长报告在本地保留开头并按分段挑选含判断的材料。DeepSeek 拟检索词，调用搜索与网页读取，只把可用的补充材料交给写作。输入资料和检索记录只进加密包。
3. Flash 一次做选题和选图，一次读原图。Pro 一次完成全文。搜索最多两次，读取最多三次，无需补查时跳过。只在本地检查格式，问题留给审阅，不自动返工或重复提交超时请求。每次手动启动独立计费。正文收在一个具体的投行判断。固定邀请由排版程序单独添加一次，不声称原文已上传。
4. 程序把中卡放在第二或第三节后较接近文章中点的节间，末尾使用原图和原署名格式。核对文字、原图字节和顺序。任何一张指定图片缺失都不能通过排版。HTML 内嵌图片供离线审阅。微信体积测算按替换成图床地址估计，最终展示仍需平台验证。
5. 人工看标题是否在开头兑现、是否学到一种判断方法、是否想翻另一张表。decision.json 的 editorial_notes 标记标题堆金额、辩论腔、步骤腔和讲课式过渡，附行号供人工复核。提示不会删除原文或追加模型调用。该文件另记录格式提示，工作流成功仅表示拿到审阅包。没有自动发布步骤。

## 输入与复现

空 READING_PROOF_SELECTOR 使用固定的大摩对照案例。优先恢复 MinerU 文本，若缺失会使用旧文译摘。三张图固定以便前后比较，有相同像素的 MinerU 原图就优先取用。该案例另带公司披露入口和地区差额计算，在线不可用时可能使用已核对的历史数值。看 input.json、calculation.json 和 evidence.json 判断当次实际来源。

其他稿可传仓库密钥 READING_PROOF_SELECTOR，内容是一个 JSON 对象。key 为既有私有生成缓存或交接压缩包的对象名，sha256 为其中目标 source_mineru.md 的原始字节摘要。report 是尾注题名，author 是撰稿署名，institution 是标题前缀，as_of 是资料截止日 YYYY-MM-DD，domains 是允许使用的公开资料域名数组，figure_count 是选图上限，取 1 至 5。指定来源未找到时任务停止。只在手动审阅使用此选择器。不要把私有参数、解密私钥或运行包提交到仓库。

本地已有解析目录时也可在隔离目录配置 DEEPSEEK_API_KEY，运行 scripts/preview_readings_once.py --mineru 目录 --metadata 元数据文件。元数据使用上述编辑字段。准备好 review/mid.jpg 与 review/footer.jpg 后运行 scripts/reading_proof_layout.py。输出含私有资料，妥善保存。

云端包 sealed-review 保留一天，使用与工作流内收件人证书匹配的私钥解密 CMS，得到 tar.gz。article.html 是审阅稿，article.md 是模型原稿。plan.txt、charts.txt、draft.txt、calls.json 和 usage.json 用于回查模型及修改过程。layout.json 记载图片顺序、校验和、正文长度和估算体积。

本地回归命令为 python3 -m unittest discover -s scripts -p 'test_reading_proof*.py'。测试使用模拟模型覆盖通用路径，真实文风仍要逐稿审阅。
