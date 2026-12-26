"""Short editorial questions for two independently verified public titles.

Only include an angle shared by both verified editions. The notes are ways to read a
comparison, not quotations or assertions about the contents of either report.
"""
from __future__ import annotations

import re

CHINA_EQUITY = (r"中国(?:股市|股票|权益市场|(?:策略|(?:20\d{2}年?)?战略展望).{0,50}(?:股票|股市|[AH]股))|"
                r"\b(?:china|chinese) (?:equities|stocks|equity (?:market|strategy))\b")
EQUITY_TASK = r"展望|策略|战略|复盘|回顾|教训|年度预测|\b(?:outlook|strategy|review|lessons)\b"


def china_equity_reading(title):
    return bool(re.search(CHINA_EQUITY, title, re.I) and re.search(EQUITY_TASK, title, re.I))


# Match research questions across language variants, without inferring an
# industry from a generic question ("what next?") or an issuer name.
SPECIFIC = (
    ((r"中国股市|中国股票|中国权益市场|china (?:equities|equity market|market[- ]wise)|chinese equities", r"调整|波动|回撤|抛售|复盘|drawdown|sell[- ]?off|correction|pullback"),
     "中国股市调整时，指数变化能代表多少只股票？",
     "选同一个观察区间，分别看市值加权指数、等权组合和下跌股票占比。把境内外市场分开，再检查行情是否集中于少数大市值公司。"),
    ((r"亚洲|亚太|\basia(?:n)?\b", r"工业|制造业|industrial|manufacturing", r"资本开支|资本支出|投资周期|capex|capital expenditure|investment cycle"),
     "亚洲制造业投资周期是否扩展到更多行业？",
     "先比较相同国家和行业样本中的设备订单、资本开支和实际投产。区分价格上涨与设备数量增长，再看增长是否集中在几个大型项目上。"),
    ((r"中国|china", r"公司利润|企业盈利|corporate earnings|corporate profits",r"宏观|GDP|经济增长|economic growth"),
     "为什么经济增长与每股盈利可能不同步？",
     "先对齐经济活动的地区与上市公司的收入来源，再分解利润率和股本变化。核对指数成份调整，最后比较同一币种下的总利润和每股盈利增速。"),
    ((r"中国(?:经济|宏观)?[ :：_-]*(?:20\d{2}年?)?[ :：_-]*(?:经济|宏观)?展望|\bchina(?: macro| economic)?[ _:-]+(?:20\d{2}[ _:-]+)?(?:economic |macro )?outlook\b",),
     "两份中国经济展望的增长预测，差别来自哪里？",
     "对齐预测年份和数据截止日。分别列出消费、投资和净出口的增长贡献，标明不变价或现价。跨年展望先看重叠年份，再核对基期修订。"),
    ((r"超大规模(?:云|企业|数据中心)|云巨头|大型云厂商|\bhyperscalers?\b", r"资本开支|资本支出|融资|\bcapex\b|funding|financing|债券|issuance"),
     "大型云厂商增加资本开支，需要新借多少钱？",
     "从同一财年的现金资本开支中扣除可用经营现金流，再单列租赁付款和到期债务。将缺口与净融资对照，避免把再融资全部算作扩张资金。"),
    ((r"GOAL[ _:-]*POSITIONING|全球资产配置.{0,8}仓位|跨资产.{0,8}仓位",),
     "跨资产仓位的改变来自交易，还是价格波动？",
     "用旧权重和期间回报计算不交易时的新权重，再与新一期披露值比较。核对两期样本是否一致，尤其要区分调查、期货持仓和模型估算。"),
    ((r"(?:半导体|芯片|semiconductor|chip)",r"MATCH\s*(?:法案|Act)|S\.\s*6088\b"),
     "两份芯片政策研究采用了哪一版文本？",
     "按报告日期记录对应的文本版本、所涉设备类别和实施时间。把可能受影响的订单与已经确认的收入分开，两期测算只比较相同的产品范围。"),
    ((r"中国(?:在线|网络|手机)游戏|china(?:'s)? (?:online|mobile) gam(?:ing|es)",),
     "新游戏上线和收入确认之间隔了多久？",
     "按游戏列出上线日、首月流水和确认收入的期间，区分新产品首发和老产品活动。比较增长率时，先统一平台分成前后的口径。"),
    ((r"中国(?:太阳能|光伏)|china(?:'s)? (?:solar|photovoltaic)",r"利润|盈利|价格|margin|profitab|pricing"),
     "光伏价格变化如何传到每瓦利润？",
     "在产业链的同一环节对照每瓦售价、单位成本和产能利用率。把库存减值单列，检查两期利润变化有多少来自当期生产。"),
    ((r"预测|展望|outlook|forecast", r"服务器|server", r"BMC|基板管理控制器"),
     "服务器出货和控制器用量各贡献了多少增量？",
     "先按机型核对每台服务器的控制器数量，再看客户验证时间和新旧芯片切换。换算需求时保留同一批客户与统计期间。"),
    ((r"中国(?:新能源车|新能源汽车|电动车)|\bchina (?:nev|ev|electric vehicle)s?\b", r"订单|周报|weekly|orders"),
     "中国新能源车周报中，新增订单与交付量怎样对照？",
     "把订单日、交付日和上牌日分成三列，统一样本品牌和周末截止日。核对退订是否扣除、新车型是否刚纳入统计。若无法跟踪同一批订单，分列两条趋势，避免直接计算转化率。"),
    ((r"物业数据监测|property (?:data )?monitor", r"香港|hong kong", r"中国大陆|内地|mainland"),
     "内地与香港的地产周报，哪些数据可以放在一起比较？",
     "按城市和房屋类型分行，另列成交、登记和银行估价的日期。比较同一指标的变化方向，标清样本和基期。若一边只有估值、另一边只有成交价，保留两列分别呈现。"),
    ((r"电子元件|电子零部件|electronic components?", r"出货统计|出货数据|shipment (?:data|statistics)"),
     "两期电子元件出货统计，环比变化受工作日影响多大？",
     "先核对出货金额和数量是否分列，再按相同地区、品类和币种换算每个工作日的出货量。报告修订了上月数据时，以同一版数据计算环比。"),
)


def specific_topics(text):
    return {f"specific:{index}" for index, (patterns, _, _) in enumerate(SPECIFIC)
            if all(re.search(pattern, text, re.I) for pattern in patterns)}


# Require each pattern on BOTH sides. A broad topic or a ticker by itself
# cannot justify an interpretation. Order the most specific questions first.
ANGLES = SPECIFIC + (
    ((CHINA_EQUITY, EQUITY_TASK),
     "中国股市策略报告换了预测年份，怎样复核原先的判断？",
     "先确认两份报告采用的市场和基准。若都覆盖同一年，逐项对照当年每股盈利预测、估值倍数和股息假设。若年份没有重叠，保留旧报告的发布日期和原始预测，等同口径数据公布后再核对。"),
    ((r"深南电路|002916\.SZ|shennan circuits", r"资本支出|资本开支|投资项目|扩产|capex|investment projects?"),
     "深南电路的融资计划和扩产项目怎样一一核对？",
     "按项目列出资金用途、计划投资额和预计投产时间，在原文中核对项目名称与地点。若报告只写了融资总额，先保留未分配项。区分筹资完成、设备到位与客户验收三个日期。"),
    ((r"信骅|信驊|Aspeed|5274\.TWO", r"BMC|AST2[0-9]{3}|基板管理控制器"),
     "信骅的 BMC 需求预测如何与芯片换代进度对照？",
     "把服务器平台、每台芯片数量和客户验证日期分开记录。在相同季度对比新旧型号的出货量，先扣除旧型号被替代的部分，再核对需求增量。"),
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


def add_comparisons(rows, originals=None, subjects=None):
    originals = originals or {}
    subjects = subjects or {}
    def text(item):
        return item["title"] + " " + originals.get(item.get("path"), "") + " " + subjects.get(item.get("path"), "")
    used = set()
    for row in rows:
        if not row.get("related"):
            continue
        for patterns, question, note in ANGLES:
            if question in used or not all(re.search(p, text(row), re.I) for p in patterns):
                continue
            if not any(all(re.search(p, text(other), re.I) for p in patterns) for other in row["related"]):
                continue
            row["comparison"] = dict(question=question, note=note)
            used.add(question)
            break
