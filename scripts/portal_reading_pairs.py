"""Short editorial questions for two independently verified public titles.

Only include an angle shared by both titles. The notes are ways to read a
comparison, not quotations or assertions about the contents of either report.
"""
from __future__ import annotations

import re

# Require each pattern on BOTH sides. A broad topic or a ticker by itself
# cannot justify an interpretation. Order the most specific questions first.
ANGLES = (
    ((r"人民币|CNY|CNH|RMB", r"中间价|定盘|固定(?:汇率)?模型|fixing|fix model"),
     "两期人民币中间价模型，怎样比较预测误差？",
     "将每期模型预测值与对应交易日公布的中间价配对。用预测值减去当日中间价，再比较两期误差的方向和绝对值。直接相减两期预测值只能看到预测水平的变化。"),
    ((r"人工智能|(?<![a-z])AI(?![a-z])|算力", r"资本支出|资本开支|capex|capital expenditure"),
     "企业预算和宏观投资增速可以直接对照吗？",
     "先列出样本公司、地区和期间。把公司预算换成当年落地的设备与建设支出，再看其中多少属于本地投资。进口设备和跨年建设要分别处理。"),
    ((r"功率半导体|功率芯片|power semiconductor",),
     "从终端需求到厂商利润，中间还要核对什么？",
     "把同一终端的器件用量、平均售价和库存并排列出，再按产品线核对毛利率。不同厂商的汽车和服务器业务占比可能相差很大，先比较相同应用。"),
    ((r"CoWoS|先进封装|advanced packaging",),
     "两份封装研究的产能单位能否换算？",
     "给每个产能数字标出工艺、计量单位和投产月份。若一份按晶圆、另一份按封装件计量，先找每片可切割数量与良率。缺一项就把两组数据分列。"),
    ((r"10\s*[sy年]\s*[-/至与]?\s*30\s*[sy年]", r"新兴市场|emerging market|\bEM\b", r"美元|USD|\$"),
     "怎样把几期曲线拼成可比的时间序列？",
     "在每个观察日记录同一发行人的两个期限，逐期计算长端减短端。若样本券换了，先检查信用等级、流动性和剩余期限，再解释斜率变化。"),
    ((r"AI\s*(?:服务器|servers?)|人工智能服务器",),
     "两份报告中的 AI 服务器收入按整机还是零件计算？",
     "对照出货单位、关键零件由谁采购以及收入确认时点。若一份按机柜、另一份按服务器台数计，先核对每柜台数，再比较销量和单价。"),
    ((r"农业银行|Agricultural Bank of China|1288\.HK",),
     "农行两期研究中的净息差假设怎样核对？",
     "先找两期材料各自采用的贷款收益率和存款成本。如果一份是管理层表述，另一份是研究员预测，分开标注。再按相同的报告期复核净息差。"),
    ((r"迪士尼|\bDisney\b", r"财季|季度|(?:FY|F)?[1-4]Q\d{2}|Q[1-4]"),
     "迪士尼跨财季比较，怎样排除假期错位？",
     "先找各财季实际覆盖的周数和假期，再逐项对照乐园客流、人均消费和流媒体订阅。区分已经披露的结果和下一季度的预测值。"),
)


def add_comparisons(rows):
    used = set()
    for row in rows:
        if not row.get("related"):
            continue
        for patterns, question, note in ANGLES:
            if question in used or not all(re.search(p, row["title"], re.I) for p in patterns):
                continue
            if not any(all(re.search(p, other["title"], re.I) for p in patterns) for other in row["related"]):
                continue
            row["comparison"] = dict(question=question, note=note)
            used.add(question)
            break
