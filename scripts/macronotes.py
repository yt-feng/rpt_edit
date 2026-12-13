"""Prepare one audio-only edition using verified public archive articles. Never posts."""
from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta
import hashlib
import json
from pathlib import Path
import re
from zoneinfo import ZoneInfo

from buffer_articles import Article, candidates, is_public

TZ = ZoneInfo("Asia/Shanghai")
PILOT = Path(__file__).with_name("macronotes_pilot.json")
DISCLAIMER = "本期使用 AI 合成语音。节目仅供研究交流。"
DIGITS = "零一二三四五六七八九"
TOPICS = [
    ("进出口贸易", "出口|进口|贸易|海关|关税|供应链"),
    ("货币政策", "政策利率|美联储|加息|降息|货币政策|央行"),
    ("就业与收入", "工资|就业|劳动力|劳动参与|工时|家庭收入"),
    ("物价与消费", "消费|通胀|物价|零售|CPI|PPI"),
    ("运输与物流", "运费|吞吐|港口|集装箱|航运|货运"),
    ("公共财政", "税收|税率|财政|房产税|地方债|税优"),
    ("能源市场", "原油|天然气|发电|用电|电网|能源"),
    ("城市与住房", "租金|房贷|楼市|住房|写字楼|房价"),
    ("电力与基础设施", "电力|电价|电网|电池|高铁|交通|城市|基建|基础设施"),
    ("生产与投资", "固定资产|投资额|工业|制造|生产率|生产总值|增长目标|资本开支"),
    ("数字经济", "平台|电商|数字经济|软件|互联网|智能手机|游戏|数据中心"),
    ("农产品与食品", "农产品|小麦|大豆|粮食|食品|农业|农民|玉米|咖啡"),
    ("产业与技术", "专利|制造业|电动车|半导体|新能源车|人工智能|算力"),
    ("人口与教育", "人口|教育|上学|入学|学生|家庭|老龄化"),
    ("汇率与跨境资金", "汇率|跨境|外汇|国际收支"),
]
CITIES = "全球 美国 中国 香港 日本 欧洲 印度 越南 韩国 英国 加拿大 亚太 澳大利亚 德国 法国 阿根廷 巴西 牙买加 墨西哥 东南亚".split()
LEXICON = {
    "GDP": "国内生产总值", "CPI": "居民消费价格指数", "PPI": "生产者价格指数",
    "PMI": "采购经理指数", "WTO": "世界贸易组织", "AI": "人工智能",
    "OECD": "经合组织", "IMF": "国际货币基金组织", "ADB": "亚洲开发银行",
    "FDI": "外商直接投资", "ETF": "交易型开放式指数基金",
}
OMIT = re.compile(r"目标价|买入|卖出|个股|持仓|评级|增持|减持|荐股|静态市盈率|做多|做空|政治|选举|制裁|战事|冲突|袭击|军事|防务|国防|武器|任何地图|本书中|版权声明|我们预计")
VISUAL = re.compile(r"图表?\s*\d|表\s*\d|这张图|这张表|上图|下图|原文第|详见|标题里|下文|如下|前文|红线|左轴|右轴|见附|扫码|点击|下页|这一页|北京时间今天|今天|昨天|明天")


def key(article: Article) -> str:
    return hashlib.sha256((article.report_key or article.fingerprint).encode()).hexdigest()[:24]


def spelled(value: str) -> str:
    return "".join(DIGITS[int(c)] for c in value)


def quantity(value: str) -> str:
    # Limit unexpected amounts/IDs rather than silently guessing units.
    integer, _, fraction = value.partition(".")
    if len(integer) > 8 or (len(integer) > 1 and integer[0] == "0"):
        raise ValueError("unexpected quantity")
    number = int(integer)
    if number >= 10000:
        hi, lo = divmod(number, 10000)
        body = quantity(str(hi)) + "万"
        if lo:
            body += ("零" if lo < 1000 else "") + ("一" if 10 <= lo < 20 else "") + quantity(str(lo))
    elif number < 10:
        body = DIGITS[number]
    else:
        body = ""
        for step, unit in ((1000, "千"), (100, "百"), (10, "十"), (1, "")):
            digit, number = divmod(number, step)
            if digit:
                body += ("" if digit == 1 and step == 10 and not body else DIGITS[digit]) + unit
            elif body and number and not body.endswith("零"):
                body += "零"
    return body + ("点" + spelled(fraction) if fraction else "")


def spoken(text: str) -> str:
    text = re.sub(r"《[A-Za-z0-9 ,.’:&-]+》", "研究报告", text)
    text = re.sub(r"FY(\d{4})(?!\d)", lambda m: spelled(m[1]) + "财年", text)
    text = text.replace("——", "，").replace("·", "，")
    text = re.sub(r"（[a-zA-Z ,.'éÉáÁ-]+）", "", text)
    text = re.sub(r"[A-Za-z]+", lambda m: LEXICON.get(m[0], m[0]), text)
    text = re.sub(r"(?<=\d),(?=\d{3}(?:\D|$))", "", text)
    text = re.sub(r"(?<!\d)((?:19|20)\d{2})[—至到-]((?:19|20)\d{2})年",
                  lambda m: spelled(m[1])+"年到"+spelled(m[2])+"年", text)
    text = re.sub(r"(?<!\d)((?:19|20)\d{2})(?=年)", lambda m: spelled(m[1]), text)
    text = re.sub(r"(?<=[\d%])[—至~-](?=\d)", "到", text)
    text = re.sub(r"(?<![\d.])(\d+(?:\.\d+)?)到(\d+(?:\.\d+)?)%", r"\1%到\2%", text)
    text = re.sub(r"(?<!\d)(?:-|−)(?=\d)", "负", text)
    text = re.sub(r"(\d+(?:\.\d+)?)(%?)", lambda m: ("百分之" if m[2] else "") + quantity(m[1]), text)
    text = re.sub(r"[、；：，（）]", "，", text)
    text = re.sub(r'[“”「」《》‘’"\s]', "", text)
    text = re.sub(r"，+([。！？])", r"\1", re.sub("，+", "，", text))
    if re.search(r"[^\u4e00-\u9fff，。！？]", text):
        raise ValueError("unsupported spoken notation")
    return text


def article_script(article: Article) -> dict | None:
    issuer, _, headline = article.title.partition("：")
    if not headline:
        issuer, headline = "", article.title
    if issuer and not re.fullmatch(r"[\u4e00-\u9fff]{2,16}", issuer):
        return None
    topic = next((subject for subject, pattern in TOPICS if re.search(pattern, headline)), "")
    if not topic or OMIT.search(headline):
        return None
    location = next((city for city in CITIES if city in headline), "")
    focus = location + topic
    # A contiguous excerpt preserves attribution. Stop at the first passage requiring a visual.
    paragraphs = []
    length = 0
    for text in article.paragraphs[:10]:
        if VISUAL.search(text) or OMIT.search(text):
            break
        try:
            narration = spoken(text)
        except ValueError:
            break
        # Crop at sentence boundaries. Do not resume beyond a skipped sentence.
        block = ""
        for line in re.findall(r"[^。！？]+[。！？]", narration):
            if length + len(block) + len(line) > 880 or max(map(len, line.split("，"))) > 59:
                break
            block += line
            if length + len(block) >= 695 and block.endswith("。"):
                break
        if block:
            paragraphs.append(block)
            length += len(block)
        if block != narration or (length >= 695 and block.endswith("。")):
            break
    if len(paragraphs) < 2 or length < 395 or not paragraphs[-1].endswith("。"):
        return None
    day = datetime.strptime(article.slug[:8], "%Y%m%d")
    title = f"{focus}｜{issuer}研究选读 · {day.month}月{day.day}日"
    credit = f"，研究来自{issuer}" if issuer else ""
    intro = spoken(f"欢迎收听宏观笔记。今天关注{focus}。"
                   f"以下节选自{day.month}月{day.day}日发布的中文导读{credit}。")
    closing = "以上是这篇导读的节选。文章全文和出处，放在本期节目简介里。感谢收听，我们下期见。"
    summary = re.split(r"(?<=[。！？])", article.paragraphs[0])[0]
    return {"slug": article.slug, "title": title, "summary": summary,
            "chapters": {"1": focus, str(len(paragraphs) + 1): "延伸阅读"},
            "paragraphs": [intro, *paragraphs, closing]}


def select(today: date, history: dict, pool: list[Article], verify=is_public) -> dict:
    if today.strftime("%Y%m%d") in history:
        raise ValueError("edition already exists")
    pilot = json.loads(PILOT.read_text(encoding="utf-8"))
    used = set(history.values())
    for a in sorted(pool, key=lambda x: x.slug != pilot["slug"]):
        if key(a) in used:
            continue
        age = (today - datetime.strptime(a.slug[:8], "%Y%m%d").date()).days
        if not 0 <= age < 7:
            continue
        script = pilot if a.slug == pilot["slug"] else article_script(a)
        if script and verify(a):
            return {**script, "url": a.url, "source_key": key(a), "day": today.isoformat(),
                    "fingerprint": a.fingerprint, "source_title": a.title}
    raise RuntimeError("No eligible verified article. No audio will be uploaded.")


def write_bundle(edition: dict, output: Path, models: Path, *, primary_only=False) -> None:
    from macronotes_voice import render

    output.mkdir(parents=True, exist_ok=True)
    audio = output / "episode.mp3"
    stats = render(edition["paragraphs"], audio, models, primary_only=primary_only)
    if not 70 <= stats["duration"] <= 420 or len(stats["starts"]) != len(edition["paragraphs"]):
        raise ValueError("invalid duration or missing paragraph")
    sections = [DISCLAIMER, edition["summary"]]
    timeline = []
    for i, label in edition["chapters"].items():
        minutes, seconds = divmod(int(stats["starts"][int(i)]), 60)
        timeline.append(f"{minutes:02d}:{seconds:02d}  {label}")
    sections.append("\n".join(timeline))
    if edition.get("references"):
        sections.append("演算示例（假设金额，单位为美元）\n直接进口 60，本地增加值为 100 − 60 = 40。"
                        "\n改用本地面料后，直接进口 40，供应商进口 12，本地增加值为 100 − 40 − 12 = 48。")
    sections += [label + "\n" + url for label, url in edition.get("references", [])]
    sections.append("延伸阅读 · KC桌面\n" + edition["url"])
    (output / "shownotes.txt").write_text("\n\n".join(sections) + "\n", encoding="utf-8")
    (output / "transcript.txt").write_text("\n\n".join(edition["paragraphs"]) + "\n", encoding="utf-8")
    record = {**edition, "edition_version": 2, "audio": stats, "sha256": hashlib.sha256(audio.read_bytes()).hexdigest()}
    (output / "episode.json").write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(edition["title"], edition["url"], round(stats["duration"], 2), "seconds")


def choose_replacement(day, ledger, pool, original_key, preview_slug, verify=is_public):
    if bool(original_key) == bool(preview_slug):
        raise ValueError("Choose a single redub or preview")
    if original_key:
        if ledger.get(day.strftime("%Y%m%d")) != original_key:
            raise ValueError("No matching edition to redub")
        selected = [a for a in pool if key(a) == original_key]
    else:
        selected = [a for a in pool if a.slug == preview_slug]
    return select(day, {}, selected, verify=verify)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--day", type=date.fromisoformat, default=datetime.now(TZ).date())
    parser.add_argument("--history", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--models", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--redub-key", default="")
    mode.add_argument("--preview-slug", default="")
    args = parser.parse_args()
    ledger = json.loads(args.history.read_text(encoding="utf-8"))
    pool = candidates(args.day, days=7)
    if args.redub_key or args.preview_slug:
        edition = choose_replacement(args.day, ledger, pool, args.redub_key, args.preview_slug)
        write_bundle(edition, args.output, args.models, primary_only=True)
        return
    for attempt in range(3):
        edition = select(args.day, ledger, pool)
        try:
            write_bundle(edition, args.output, args.models)
            return
        except RuntimeError as exc:
            if not str(exc).startswith("Speech verification failed") or attempt == 2:
                raise
            print("Skipped an unverified narration", edition["url"])
            ledger[f"rejected-{attempt}"] = edition["source_key"]


if __name__ == "__main__":
    main()
