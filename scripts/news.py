"""AI 新闻：采集候选、去重过滤、检查写手的草稿。

三类免费来源，全是只读的公开接口（不碰 X API，X 读取要花钱）：
1. Hacker News 官方 Firebase 接口：首页和 best 里标题和 AI 有关的故事，分数和评论数可以引用。
2. 各家官方博客的 RSS/Atom。Anthropic 和 Meta AI 没有官方 feed（见 FEEDS 上面的说明）。
3. Hugging Face 每日论文：点赞数可以引用。

每个来源独立失败：一个挂了只记进 errors，不拖垮别的来源。
run.py 负责排时段、调写手、发布；这里不碰仓库、不发帖，所以预览可以在 STOP 存在时跑。
"""
import html
import json
import logging
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zlib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from hashlib import sha1
from functools import partial
from typing import NamedTuple

from post import AI_TELLS, NUMBER, find_problems

LOGGER = logging.getLogger(__name__)
USER_AGENT = "TenDollarAgent-news/1.0 (+https://github.com/tendollaragent/hq)"
FETCH_DEADLINE = 25        # 单个请求最多花几秒（含对方一点一点喂数据的情况）
SOCKET_TIMEOUT = 10        # 单次读写最多等几秒；总耗时最坏是 FETCH_DEADLINE + 这个
MAX_BODY_BYTES = 3_000_000  # OpenAI 的 feed 约 0.9MB，留足余量

HN_API = "https://hacker-news.firebaseio.com/v0"
HN_SCAN_TOP = 60           # 首页前 60 条（两页）
HN_SCAN_BEST = 30          # best 前 30 条
HN_MIN_POINTS = 50         # 分数太低没什么好引用的
HN_MAX_AGE = timedelta(hours=48)
HN_KEEP = 10
HN_WORKERS = 4             # 实测 12 路并发时 Firebase 会拒绝连接（一次丢了四成），4 路稳
HN_TRIES = 2               # 单条失败后再试一次
HN_RETRY_PAUSE = 1
HN_STAGE_BUDGET = 60       # 取故事这一步总共最多花几秒，超了剩下的不取

FEED_MAX_AGE = timedelta(hours=48)
FEED_KEEP = 5              # 每个 feed 最多留最新几篇

HF_PAPERS_URL = "https://huggingface.co/api/daily_papers"
HF_PAPER_PAGE = "https://huggingface.co/papers"
HF_DAYS = 3                # 今天和前两天的每日论文（周末没有）
HF_MIN_UPVOTES = 20
HF_KEEP = 6

SUMMARY_CHARS = 400
SAFE_URL = re.compile(r"^https?://[^\s)]+$")  # Bluesky 的链接标注遇到空白或右括号就截断，这样的链接不用
URL_IN_TEXT = re.compile(r"https?://[^\s)]+")
TRACKING_PARAMS = {"fbclid", "gclid", "ref", "ref_src", "source", "mc_cid", "mc_eid"}
TITLE_MIN_CHARS = 25       # 标题至少这么长，才拿它去老帖子里查是否提过

# 只想要 AI 话题：缩写区分大小写（"ai" 不算），其余词不区分
AI_ACRONYMS = re.compile(r"\b(?:AI|A\.I\.|LLMs?|GPTs?|RAG|AGI|GPUs?|TPUs?|MCP|VLMs?|SLMs?)\b")
AI_WORDS = re.compile(
    r"\b(?:openai|anthropic|chatgpt|gemini|gemma|deepmind|deepseek|mistral|llama|qwen|grok|copilot|claude|codex"
    r"|midjourney|perplexity|ollama|hugging ?face|nvidia|cuda|artificial intelligence|machine learning"
    r"|deep learning|neural|language models?|foundation models?|diffusion|agentic|fine-?tun\w*|embeddings?"
    r"|transformers?|chatbots?|multimodal|reinforcement learning|prompt injection|gpt-?\d\S*)\b", re.IGNORECASE)
AI_DOMAINS = ("openai.com", "anthropic.com", "deepmind.google", "ai.meta.com", "huggingface.co", "mistral.ai", "x.ai")

# 不碰的话题：政治、战争、选举，以及加密货币（规矩第 3 条：不谈钱）。宁可误伤，拿不准就跳过
SKIP_TOPICS = re.compile(
    r"\b(?:elections?|voters?|voting|ballots?|partisan|politic\w*|trump|biden|vance|obama|kamala|desantis|newsom"
    r"|republicans?|democrats?|gop|maga|liberals?|conservatives?|left-wing|right-wing|woke"
    r"|congress\w*|senate|senators?|white house|parliament\w*|prime minister|president|lawmakers?|legislat\w*"
    r"|governor|immigra\w*|border|deport\w*|tariffs?|sanctions?"
    r"|wars?|warfare|ukraine|russia\w*|gaza|israel\w*|palestin\w*|hamas|iran\w*|taiwan|north korea|nato"
    r"|pentagon|military|abortion|protest\w*|supreme court"
    r"|crypto\w*|bitcoin|ethereum|memecoins?|nfts?|airdrops?)\b", re.IGNORECASE)

NUMBER_WORDS = re.compile(
    r"\b(?:two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|dozens?|twenty|thirty|forty|fifty"
    r"|hundreds?|thousands?|millions?|billions?|trillions?|double[sd]?|triple[sd]?|half)\b", re.IGNORECASE)
HASHTAG = re.compile(r"(?<!\w)#\w+")
MENTION = re.compile(r"@\w")
BUDGET = "$10"             # 我自己唯一能提的数字：起步资金（CHARTER.md）
ALLOWED_HASHTAG = "#AI"


class Feed(NamedTuple):
    name: str
    aliases: tuple          # 帖子里提到其中任何一个就算点名了来源
    url: str
    ai_only: bool = False   # 综合类博客：只留标题或摘要提到 AI 的
    skip_paths: tuple = ()  # 链接里带这些片段的不要（营销类栏目）


# 2026-12-16 逐个请求过，下面这些返回的都是真 feed。
# 没有官方 feed 所以没收：Anthropic（/rss.xml /news/rss.xml /feed.xml 等全是 404，页面里也没有 feed 链接）、
# Meta AI（ai.meta.com/blog 没有 feed，/rss 只会跳回首页）、xAI（x.ai 返回 403，/news/rss.xml 跳到别的域名）。
# Meta 的两个 feed 是 Meta 工程博客和新闻室，不是 Meta AI 博客。
# 没收：Hugging Face 博客（混着社区投稿）、AWS 机器学习博客（教程和营销为主）。
FEEDS = (
    Feed("OpenAI", ("OpenAI",), "https://openai.com/news/rss.xml", skip_paths=("/customer-stories/",)),
    Feed("Google DeepMind", ("Google DeepMind", "DeepMind"), "https://deepmind.google/blog/rss.xml"),
    Feed("Google", ("Google",), "https://blog.google/innovation-and-ai/technology/ai/rss/"),
    Feed("Google Research", ("Google Research",), "https://research.google/blog/rss/"),
    Feed("Microsoft Research", ("Microsoft Research", "Microsoft"), "https://www.microsoft.com/en-us/research/feed/"),
    Feed("NVIDIA", ("NVIDIA",), "https://blogs.nvidia.com/feed/", ai_only=True),
    Feed("Meta Engineering", ("Meta",), "https://engineering.fb.com/category/ai-research/feed/"),
    Feed("Meta", ("Meta",), "https://about.fb.com/news/feed/", ai_only=True),
    Feed("Mistral AI", ("Mistral",), "https://mistral.ai/news/rss"),
    Feed("Apple Machine Learning Research", ("Apple",), "https://machinelearning.apple.com/rss.xml"),
)


# ---------- 网络和解析 ----------

def fetch_bytes(url, deadline=FETCH_DEADLINE, socket_timeout=SOCKET_TIMEOUT, max_bytes=MAX_BODY_BYTES):
    """GET 一个固定的公开地址。总耗时超过 deadline 或正文（解压后也算）超过 max_bytes 就放弃。
    用 read1：每次最多读一次 socket，对方一点点挤数据也拖不住我们。"""
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    give_up_at = time.monotonic() + deadline
    chunks, size = [], 0
    with urllib.request.urlopen(request, timeout=socket_timeout) as response:
        gzipped = response.headers.get("Content-Encoding", "").lower() == "gzip"  # DeepMind 不管我们要不要都压缩
        while True:
            if time.monotonic() > give_up_at:
                raise TimeoutError(f"{url} 超过 {deadline} 秒还没读完")
            chunk = response.read1(65536)
            if not chunk:
                break
            size += len(chunk)
            if size > max_bytes:
                raise ValueError(f"{url} 正文超过 {max_bytes} 字节")
            chunks.append(chunk)
    body = b"".join(chunks)
    if not gzipped:
        return body
    try:
        body = zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(body, max_bytes + 1)  # 带上限，防压缩炸弹
    except zlib.error as e:
        raise ValueError(f"{url} gzip 解压失败：{e}") from e
    if len(body) > max_bytes:
        raise ValueError(f"{url} 解压后超过 {max_bytes} 字节")
    return body


def fetch_json(url):
    return json.loads(fetch_bytes(url))


def plain_text(markup):
    """feed 摘要是 HTML：去标签、解转义、压缩空白。"""
    return " ".join(html.unescape(re.sub(r"<[^>]*>", " ", markup or "")).split())


def clip(text, limit=SUMMARY_CHARS):
    return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0] + "..."


def parse_time(value):
    """RSS 的 RFC 2822 或 Atom/JSON 的 ISO 8601 -> 带时区的时间；认不出来返回 None。无时区的按 UTC。"""
    value = (value or "").strip()
    if not value:
        return None
    try:
        parsed = parsedate_to_datetime(value) if re.match(r"^[A-Za-z]{3},", value) else datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def usable_url(url):
    return bool(url) and bool(SAFE_URL.match(url))


def parse_feed(body):
    """RSS 2.0 或 Atom -> [{"title", "url", "published", "summary"}]。不是 feed、被截断、声明了 XML 实体都抛异常。"""
    if b"<!ENTITY" in body:
        raise ValueError("feed 声明了 XML 实体，不解析")
    root = ET.fromstring(body)
    kind = root.tag.rsplit("}", 1)[-1]
    if kind == "rss":
        entries = [{"title": node.findtext("title"), "url": node.findtext("link"),
                    "published": node.findtext("pubDate"), "summary": node.findtext("description")}
                   for node in root.iterfind("./channel/item")]
    elif kind == "feed":
        atom = "{http://www.w3.org/2005/Atom}"
        entries = []
        for node in root.iterfind(f"{atom}entry"):
            links = [link for link in node.iterfind(f"{atom}link") if link.get("rel", "alternate") == "alternate"]
            entries.append({"title": node.findtext(f"{atom}title"), "url": links[0].get("href") if links else None,
                            "published": node.findtext(f"{atom}published") or node.findtext(f"{atom}updated"),
                            "summary": node.findtext(f"{atom}summary") or node.findtext(f"{atom}content")})
    else:
        raise ValueError(f"不是 feed：根节点是 <{kind}>")
    return [{"title": plain_text(e["title"]), "url": (e["url"] or "").strip(), "published": parse_time(e["published"]),
             "summary": clip(plain_text(e["summary"]))} for e in entries]


def make_item(item_id, source, aliases, kind, title, url, published, summary, stats, article_url=None):
    return {"id": item_id, "source": source, "source_names": list(aliases), "kind": kind, "title": title, "url": url,
            "article_url": article_url, "published_at": published.astimezone(timezone.utc).isoformat(timespec="seconds"),
            "summary": summary, "stats": stats}


# ---------- 三类来源 ----------

def about_ai(text):
    return bool(AI_ACRONYMS.search(text) or AI_WORDS.search(text))


def on_domain(host, domains):
    return any(host == domain or host.endswith("." + domain) for domain in domains)


def fetch_feed(feed, now):
    entries = parse_feed(fetch_bytes(feed.url))
    fresh = [e for e in entries if e["title"] and usable_url(e["url"]) and e["published"]
             and timedelta(0) <= now - e["published"] <= FEED_MAX_AGE
             and not any(part in e["url"] for part in feed.skip_paths)
             and (not feed.ai_only or about_ai(f"{e['title']} {e['summary']}"))]
    fresh.sort(key=lambda e: e["published"], reverse=True)
    return [make_item(f"blog-{sha1(e['url'].encode()).hexdigest()[:10]}", feed.name, feed.aliases, "blog",
                      e["title"], e["url"], e["published"], e["summary"], {}) for e in fresh[:FEED_KEEP]]


def fetch_hn_story(story_id, give_up_at):
    """试 HN_TRIES 次；还是失败或过了总预算就返回 None：丢一些不影响挑选，丢太多由 fetch_hn 报错。"""
    for attempt in range(HN_TRIES):
        if time.monotonic() > give_up_at:
            return None
        try:
            return fetch_json(f"{HN_API}/item/{story_id}.json")
        except (urllib.error.URLError, OSError, ValueError):
            if attempt < HN_TRIES - 1:
                time.sleep(HN_RETRY_PAUSE)
    return None


def fetch_hn(now):
    top = fetch_json(f"{HN_API}/topstories.json")[:HN_SCAN_TOP]
    best = fetch_json(f"{HN_API}/beststories.json")[:HN_SCAN_BEST]
    ids = list(dict.fromkeys(top + best))
    with ThreadPoolExecutor(max_workers=HN_WORKERS) as pool:
        stories = list(pool.map(partial(fetch_hn_story, give_up_at=time.monotonic() + HN_STAGE_BUDGET), ids))
    lost = stories.count(None)
    if lost * 4 > len(ids):
        raise OSError(f"{len(ids)} 条里有 {lost} 条没取到")
    if lost:
        LOGGER.warning("Hacker News：%d 条里有 %d 条没取到，用剩下的", len(ids), lost)  # 少量丢失不影响挑选，但要留痕
    found = []
    for story in filter(None, stories):
        article = story.get("url")
        posted = datetime.fromtimestamp(story.get("time", 0), tz=timezone.utc)
        host = urllib.parse.urlsplit(article or "").netloc.lower().removeprefix("www.")
        title = plain_text(story.get("title"))
        if story.get("type") != "story" or story.get("dead") or story.get("deleted") or not title:
            continue
        if story.get("score", 0) < HN_MIN_POINTS or not timedelta(0) <= now - posted <= HN_MAX_AGE:
            continue
        if not (about_ai(title) or on_domain(host, AI_DOMAINS)):
            continue
        thread = f"https://news.ycombinator.com/item?id={story['id']}"
        found.append(make_item(f"hn-{story['id']}", "Hacker News", ("Hacker News", "HN"), "hn", title, thread, posted, "",
                               {"hn_points": story["score"], "hn_comments": story.get("descendants", 0)},
                               article_url=article if usable_url(article) else None))
    found.sort(key=lambda item: item["stats"]["hn_points"], reverse=True)
    return found[:HN_KEEP]


def fetch_papers(now):
    """今天和前两天的每日论文，按点赞排。某一天没有批次（周末，或比 HF 的最新日期还新）不算错。"""
    found, last_error = [], None
    for back in range(HF_DAYS):
        day = (now - timedelta(days=back)).date().isoformat()
        try:
            batch = fetch_json(f"{HF_PAPERS_URL}?{urllib.parse.urlencode({'date': day, 'limit': 100})}")
        except urllib.error.HTTPError as e:
            last_error = e
            continue
        for entry in batch:
            paper = entry["paper"]
            title = plain_text(paper.get("title"))
            submitted = parse_time(paper.get("submittedOnDailyAt")) or parse_time(entry.get("publishedAt"))
            if title and submitted and paper.get("upvotes", 0) >= HF_MIN_UPVOTES:
                found.append(make_item(f"hf-{paper['id']}", "Hugging Face daily papers", ("Hugging Face", "HF"), "paper",
                                       title, f"{HF_PAPER_PAGE}/{paper['id']}", submitted, clip(plain_text(paper.get("summary"))),
                                       {"hf_upvotes": paper["upvotes"], "hf_comments": entry.get("numComments", 0)}))
    if last_error and not found:
        raise last_error
    found.sort(key=lambda item: item["stats"]["hf_upvotes"], reverse=True)
    return found[:HF_KEEP]


# ---------- 去重和过滤 ----------

class Seen(NamedTuple):
    ids: set
    urls: set
    titles: set
    texts: list   # 发过的帖子正文（规整后），拿标题去里面找


def canonical_url(url):
    """同一篇文章的不同写法归成一个：忽略 http/https、www、末尾斜杠、#片段和追踪参数。"""
    parts = urllib.parse.urlsplit(url.strip())
    query = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query)
             if not k.lower().startswith("utm_") and k.lower() not in TRACKING_PARAMS]
    suffix = "?" + urllib.parse.urlencode(query) if query else ""
    return parts.netloc.lower().removeprefix("www.") + parts.path.rstrip("/") + suffix


def squash(text):
    """查重用：忽略大小写、标点和空白。"""
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def item_urls(item):
    return {canonical_url(u) for u in (item["url"], item.get("article_url")) if u}


def load_seen(posted, queue_dir, held_back=()):
    """发过的都算（含已删除的）：posted.jsonl 里出现过的新闻队列文件的故事，加上所有帖子正文里的链接。
    held_back 是预览时上午刚选中的故事，下午别再选。"""
    posted_ids = {entry["id"] for entry in posted}
    stories = list(held_back)
    for path in sorted(queue_dir.glob("news-*.json")):
        queued = json.loads(path.read_text())
        if queued["id"] in posted_ids:
            stories.append(queued["story"])
    urls = {canonical_url(url) for entry in posted for url in URL_IN_TEXT.findall(entry["text"])}
    for story in stories:
        urls |= item_urls(story)
    return Seen({story["id"] for story in stories}, urls, {squash(story["title"]) for story in stories},
                [squash(entry["text"]) for entry in posted])


def is_seen(item, seen):
    title = squash(item["title"])
    return (item["id"] in seen.ids or bool(item_urls(item) & seen.urls) or title in seen.titles
            or (len(title) >= TITLE_MIN_CHARS and any(title in text for text in seen.texts)))


def rejected(item, forbidden, seen):
    text = f"{item['title']} {item['summary']}"
    return bool(SKIP_TOPICS.search(text) or forbidden.search(text)) or not usable_url(item["url"]) or is_seen(item, seen)


def merge_hn_into_blogs(items):
    """Hacker News 的故事如果就是某篇博客或论文，合并进那一条（带上分数和评论数），不当两条。"""
    owners = {url: item for item in items if item["kind"] != "hn" for url in item_urls(item)}
    merged = []
    for item in items:
        twin = next((owners[url] for url in item_urls(item) if item["kind"] == "hn" and url in owners), None)
        if twin:
            twin["stats"] |= item["stats"]
            twin["hn_url"] = item["url"]
        else:
            merged.append(item)
    return merged


def select_items(candidates, forbidden, seen):
    """去掉：发过的、政治和加密货币话题、带私有禁用词的、链接不能安全使用的、同一篇的重复。"""
    kept, taken = [], set()
    for item in merge_hn_into_blogs([c for c in candidates if not rejected(c, forbidden, seen)]):
        marks = item_urls(item) | {squash(item["title"])}
        if not marks & taken:
            taken |= marks
            kept.append(item)
    return kept


def collect_news(now, forbidden, seen):
    """取三类来源，返回 {"fetched_at", "items", "errors"}。items 已经去重过滤，写手只能从里面挑。"""
    jobs = {"Hacker News": fetch_hn, "Hugging Face daily papers": fetch_papers,
            **{feed.name: (lambda at, feed=feed: fetch_feed(feed, at)) for feed in FEEDS}}
    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        pending = {name: pool.submit(job, now) for name, job in jobs.items()}
    candidates, errors = [], []
    for name, future in pending.items():
        try:
            candidates += future.result()
        except (urllib.error.URLError, OSError, ValueError, KeyError, TypeError, ET.ParseError) as e:  # 来源挂了或格式变了：只记下，别的来源照用
            errors.append(f"{name}: {type(e).__name__}: {str(e)[:120]}")
    return {"fetched_at": now.isoformat(timespec="seconds"), "items": select_items(candidates, forbidden, seen),
            "errors": errors}


# ---------- 检查写手的草稿 ----------

def story_numbers(story):
    text = " ".join([story["title"], story["summary"], *map(str, story["stats"].values())])
    return {n.replace(",", "") for n in NUMBER.findall(text)}


def mentions_source(text, story):
    return any(re.search(rf"\b{re.escape(name)}\b", text, re.IGNORECASE) for name in story["source_names"])


def check_post(platform, text, story, forbidden):
    problems = find_problems(platform, [text], [story["url"]])  # 长度、X 上的链接、有数字要有来源
    urls = URL_IN_TEXT.findall(text)
    body = URL_IN_TEXT.sub("", text).replace(BUDGET, "")  # 链接和 "$10" 单独验，不参与数字核对
    if platform == "bluesky":
        if urls != [story["url"]] or not text.strip().endswith(story["url"]):
            problems.append(f"必须正好一个链接，就是 {story['url']}，放在最后")
        if [tag for tag in HASHTAG.findall(body) if tag != ALLOWED_HASHTAG] or len(HASHTAG.findall(body)) > 1:
            problems.append(f"话题标签最多一个，只能是 {ALLOWED_HASHTAG}")
    else:
        if urls or "#" in text:
            problems.append("X 上不放链接和话题标签")
    if MENTION.search(body):
        problems.append("不许 @ 别人")
    for label, pattern in (("禁用内容", forbidden), ("AI 腔", AI_TELLS), ("政治或加密货币话题", SKIP_TOPICS)):
        hit = pattern.search(body)
        if hit:
            problems.append(f"含{label}：{hit.group()!r}")
    if not mentions_source(body, story):
        problems.append(f"没点名来源，要写出 {' 或 '.join(story['source_names'])}")
    unknown = {n.replace(",", "") for n in NUMBER.findall(body)} - story_numbers(story)
    if unknown:
        problems.append(f"有来源里找不到的数字：{sorted(unknown)}")
    story_words = {word.lower() for word in NUMBER_WORDS.findall(f"{story['title']} {story['summary']}")}
    unknown_words = {word.lower() for word in NUMBER_WORDS.findall(body)} - story_words
    if unknown_words:
        problems.append(f"有来源里没有的数量词：{sorted(unknown_words)}")
    return problems


def check_news_draft(draft, story, forbidden):
    """返回问题列表，空表示可以发。每个平台正好一条（一个故事一条帖子，不开串）。"""
    problems = []
    for platform in ("bluesky", "x"):
        posts = draft.get(platform)
        if not isinstance(posts, list) or len(posts) != 1 or not isinstance(posts[0], str):
            problems.append(f"{platform} 必须正好一条文字")
        else:
            problems += [f"{platform}：{problem}" for problem in check_post(platform, posts[0], story, forbidden)]
    return problems
