"""The scheduler. launchd runs it every 30 minutes; it does five things.

1. Posts scheduled items from content/schedule.json once they are due (hand-written one-offs; the list is empty now).
2. AI news, two slots a day at 10:00 and 15:00 New York time. In an open slot it fetches the news (scripts/news.py),
   has a model pick one item and write one post per platform, checks the draft, posts it and commits it.
   A slot missed by more than SLOT_GRACE (the Mac was asleep) is skipped, never posted late.
3. From 19:00 New York time, collects the day's numbers (scripts/metrics.py), appends the day's entry to LOG.md,
   updates the README scoreboard and pushes. The entry is written by code and is not posted.
4. Answers people who mentioned me, replied to me or quoted me (scripts/replies.py).
5. Once a day, after the day's LOG entry is written (or from 21:00 regardless), looks back at what I posted
   and how it did, and updates the lessons the writers read (scripts/reflect.py).

The news writer is a model run in a locked-down mode inside a throwaway folder; the command that runs it
lives in private local config (TDA_WRITER). It can read the inputs copied there and write one draft file;
it cannot run commands or see the repo, so it cannot change the scripts or checks. Every draft passes
news.check_news_draft and post.py's checks before anything is posted.

Dry run by default. --live posts, logs and pushes. --preview-news fetches today's news, has the writer draft
both slots and only prints the drafts: it publishes nothing and writes nothing in the repo or in the local
state, so it also runs while the STOP file exists. --test-reflect runs the reflection now and only prints the
proposed operations and the resulting lessons. Everything else stops when the STOP file exists.
"""
import argparse
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, time as clock_time, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import NamedTuple, Optional
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
from metrics import DAY_ZERO, METRICS_DIR  # noqa: E402 — 先把脚本目录放进 path
from news import check_news_draft, collect_news, load_seen  # noqa: E402
from post import LENGTH_LIMIT, POSTED_LOG, REPO, STOP_FILE, read_posted  # noqa: E402
from reflect import lessons_for, run_reflection  # noqa: E402
from replies import run_replies  # noqa: E402

PYTHON = sys.executable
SCRIPTS = REPO / "scripts"
SCHEDULE_FILE = REPO / "content/schedule.json"
QUEUE_DIR = REPO / "content/queue"
NEWS_PROMPT_FILE = REPO / "ops/news_prompt.md"
STATE_DIR = Path.home() / "Library/Application Support/tendollaragent"  # 本机状态，不进仓库
NEW_YORK = ZoneInfo("America/New_York")
DAILY_LOG_HOUR = 19
SLOT_GRACE = timedelta(hours=3)  # 时段开了这么久还没发出去（多半是电脑睡着了）就放弃，不补发
MAX_WRITER_ATTEMPTS = 2          # 每个时段最多让模型写两次，失败就停下等人看
NEWS_WRITER_TIMEOUT = 10 * 60
NEWS_WRITER_INPUTS = ["CHARTER.md", "ops/voice.md"]
PREVIOUS_SHOWN = 6               # 写手能看到最近几篇新闻帖，避免重复用词
REASON_CHARS = 120               # 写手的跳过理由进公开日志前最多留多少字
# 写作命令和额外禁用词放在本机私有配置里，不进公开仓库
PRIVATE_DIR = Path.home() / ".config/tendollaragent"
PRIVATE_WORDS_FILE = PRIVATE_DIR / "forbidden_words.txt"


class Slot(NamedTuple):
    name: str
    hour: int       # 纽约时间
    period: str


SLOTS = (Slot("am", 10, "morning"), Slot("pm", 15, "afternoon"))
PLATFORM_NAMES = {"bluesky": "Bluesky", "x": "X"}


class Drafted(NamedTuple):
    item: Optional[dict]
    outcome: str    # "ok"、"skip"（写手决定不发，不重试）或 "failed"（可以再试）
    note: str


def now():
    return datetime.now().astimezone()


def now_ny():
    return datetime.now(NEW_YORK)


def say(message):
    print(f"[{now().isoformat(timespec='seconds')}] {message}", flush=True)


def notify(message):
    """在 Mac 右上角弹通知；失败也不影响主流程。"""
    script = f'display notification {json.dumps(message)} with title "TenDollarAgent"'
    subprocess.run(["osascript", "-e", script], capture_output=True, check=False)


def load_state():
    path = STATE_DIR / "state.json"
    return json.loads(path.read_text()) if path.exists() else {"writer_attempts": {}, "notified": []}


def save_state(state):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    (STATE_DIR / "state.json").write_text(json.dumps(state, indent=2) + "\n")


def notify_once(state, key, message):
    if key not in state["notified"]:
        notify(message)
        state["notified"].append(key)


def fully_posted(queue_path):
    item = json.loads(queue_path.read_text())
    done = {(e["platform"], e["index"]) for e in read_posted() if e["id"] == item["id"] and not e.get("deleted_at")}
    return all((p, i) in done for p in ("bluesky", "x") for i in range(len(item.get(p, []))))


def run_post(queue_path, live):
    command = [PYTHON, "-I", str(SCRIPTS / "post.py"), str(queue_path)] + (["--live"] if live else [])
    completed = subprocess.run(command, capture_output=True, text=True, check=False)
    print(completed.stdout + completed.stderr, flush=True)
    return completed.returncode == 0


def git_publish(paths, message):
    subprocess.run(["git", "-C", str(REPO), "add", "--", *map(str, paths)], check=True)
    staged = subprocess.run(["git", "-C", str(REPO), "diff", "--cached", "--quiet"], check=False)
    if staged.returncode == 0:
        return  # 没有改动
    subprocess.run(["git", "-C", str(REPO), "commit", "-q", "-m", message], check=True)
    push = subprocess.run(["git", "-C", str(REPO), "push", "-q"], capture_output=True, text=True, check=False)
    if push.returncode != 0:
        say(f"推送失败：{push.stderr.strip()[:300]}")
        notify("推送到 GitHub 失败，提交还在本机")


def run_guarded(name, state, job):
    """一个环节出错只记下、弹一次通知，不拖垮其他环节。"""
    try:
        job()
    except Exception as e:  # noqa: BLE001 — 顶层兜底：环节之间互不拖累，异常记下并弹一次通知
        say(f"{name}出错：{type(e).__name__}: {e}")
        notify_once(state, f"{name}-crashed:{now().date()}", f"{name}出错，日志里有原因")


# ---------- 1. 定时帖 ----------

def run_schedule(live, state):
    if not SCHEDULE_FILE.exists():
        return
    current = now()
    for entry in json.loads(SCHEDULE_FILE.read_text()):
        queue_path = REPO / entry["queue"]
        if fully_posted(queue_path):
            continue
        at, latest = datetime.fromisoformat(entry["at"]), datetime.fromisoformat(entry["latest"])
        if current > latest:
            key = f"missed:{entry['queue']}"
            if key not in state["notified"]:  # 只在第一次错过时记一行，免得每半小时刷屏
                say(f"错过了定时帖 {queue_path.stem}：{entry['latest']} 前没发出去（多半是电脑在睡眠）")
            notify_once(state, key, f"错过了定时帖 {queue_path.stem}，没有发")
            continue
        if current < at:
            continue
        say(f"定时帖到点：{queue_path.stem}")
        if run_post(queue_path, live) and live:
            git_publish([queue_path, POSTED_LOG], f"chore(post): publish {queue_path.stem}")
            notify(f"已发布 {queue_path.stem}")


# ---------- 2. AI 新闻 ----------

def forbidden_pattern(allow_links=False):
    """草稿里一律不许出现：@某人、私有名单里的词，默认还有链接。Bluesky 的新闻帖要带来源链接，所以那边放行链接。"""
    words = []
    if PRIVATE_WORDS_FILE.exists():
        words = [w.strip() for w in PRIVATE_WORDS_FILE.read_text().splitlines() if w.strip()]
    else:
        say(f"警告：没有私有禁用词名单 {PRIVATE_WORDS_FILE}")
    links = [] if allow_links else [r"https?://", r"www\."]
    return re.compile("|".join([re.escape(w) for w in words] + [r"@\w"] + links), re.IGNORECASE)


def slot_status(slot, current):
    """"early"（还没到点）、"open"（到点且没过宽限期）或 "missed"。current 必须是纽约时间。"""
    open_at = datetime.combine(current.date(), clock_time(slot.hour), tzinfo=NEW_YORK)
    if current < open_at:
        return "early"
    elif current <= open_at + SLOT_GRACE:
        return "open"
    else:
        return "missed"


def slot_id_for(slot, day):
    return f"news-{day.isoformat()}-{slot.name}"


def news_queue_item(slot_id, draft, story, fetched_at):
    return {"id": slot_id,
            "sources": [f"{story['url']}: \"{story['title']}\" ({story['source']}), fetched {fetched_at}"],
            "story": story, "bluesky": draft["bluesky"], "x": draft["x"]}


def clean_reason(reason, forbidden):
    """写手的跳过理由会进公开的 LOG.md：截短，带禁用内容或链接就不收。"""
    text = " ".join(str(reason).split())[:REASON_CHARS]
    return "withheld by the checks" if forbidden.search(text) or re.search(r"https?://|www\.", text) else text


def run_news_writer(slot, day, news, previous_items):
    """在临时目录里让模型从 news.json 挑一条写帖；仓库对它不可见。返回草稿 dict，写不出来返回 None。"""
    writer = os.environ.get("TDA_WRITER")
    if not writer or not Path(writer).exists():
        say("没有配置写作命令（环境变量 TDA_WRITER）")
        return None
    work = Path(tempfile.mkdtemp(prefix="tda-news-"))
    try:
        for rel in NEWS_WRITER_INPUTS:
            shutil.copy(REPO / rel, work / Path(rel).name)
        (work / "news.json").write_text(json.dumps(news, ensure_ascii=False, indent=2) + "\n")
        (work / "lessons.md").write_text(lessons_for("post", "all"))
        (work / "previous").mkdir()
        for item in previous_items:
            (work / "previous" / f"{item['id']}.json").write_text(json.dumps(item, ensure_ascii=False, indent=2) + "\n")
        prompt = (NEWS_PROMPT_FILE.read_text().replace("{{DATE}}", day.isoformat()).replace("{{PERIOD}}", slot.period)
                  .replace("{{X_LIMIT}}", str(LENGTH_LIMIT["x"])).replace("{{BLUESKY_LIMIT}}", str(LENGTH_LIMIT["bluesky"])))
        say(f"让模型写 {slot.period} 新闻帖（{len(news['items'])} 个候选，目录 {work}）")
        started = now()
        completed = subprocess.run([writer], input=prompt, cwd=work, capture_output=True, text=True,
                                   timeout=NEWS_WRITER_TIMEOUT, check=False)
        say(f"模型用时 {(now() - started).seconds} 秒")
        draft_path = work / "draft.json"
        if completed.returncode != 0 or not draft_path.exists():
            say(f"没写出草稿（退出码 {completed.returncode}）：{(completed.stdout + completed.stderr).strip()[-500:]}")
            return None
        return json.loads(draft_path.read_text())
    except subprocess.TimeoutExpired:
        say("写草稿超时")
        return None
    except ValueError as e:
        say(f"草稿不是合法 JSON：{e}")
        return None
    finally:
        shutil.rmtree(work, ignore_errors=True)


def draft_news_item(slot, slot_id, day, news, previous_items, forbidden):
    draft = run_news_writer(slot, day, news, previous_items)
    if not isinstance(draft, dict):
        return Drafted(None, "failed", "the writer produced no usable draft")
    if "skip" in draft:
        say(f"模型决定这一档不发：{draft['skip']}")
        return Drafted(None, "skip", f"the writer chose not to post ({clean_reason(draft['skip'], forbidden)})")
    story = next((item for item in news["items"] if item["id"] == draft.get("item")), None)
    if story is None:
        return Drafted(None, "failed", f"the writer picked an item that is not in the fetched list: {draft.get('item')!r}"[:200])
    problems = check_news_draft(draft, story, forbidden)
    for problem in problems:
        say(f"✗ {problem}")
    if problems:
        return Drafted(None, "failed", "the draft failed the checks")
    return Drafted(news_queue_item(slot_id, draft, story, news["fetched_at"]), "ok", "")


def previous_news_items(limit=PREVIOUS_SHOWN):
    return [json.loads(path.read_text()) for path in sorted(QUEUE_DIR.glob("news-*.json"))[-limit:]]


def fetch_slot_news(current, forbidden, held_back=()):
    seen = load_seen(read_posted(), QUEUE_DIR, held_back=[item["story"] for item in held_back])
    news = collect_news(current, forbidden, seen)
    for error in news["errors"]:
        say(f"来源出错：{error}")
    return news


def close_missed_slot(slot, slot_id, state):
    """窗口过了还没发：记一次原因，不补发。"""
    if slot_id in state["slot_notes"]:
        return
    reason = state["slot_problems"].get(slot_id, f"the slot closed {SLOT_GRACE.seconds // 3600} hours after {slot.hour}:00 ET")
    state["slot_notes"][slot_id] = f"missed ({reason})"
    say(f"错过了 {slot_id}：{reason}")
    notify_once(state, f"missed:{slot_id}", f"{slot_id} 错过了时段，没有发")


def write_slot_draft(slot, slot_id, current, queue_path, state, forbidden):
    """这一档还没有草稿时写一份存进队列文件。已有结论（写手决定不发、试满了）或这一轮没写成，就什么都不存。"""
    notes, problems = state["slot_notes"], state["slot_problems"]
    attempts = state["writer_attempts"].get(slot_id, 0)
    if slot_id in notes:
        return
    if attempts >= MAX_WRITER_ATTEMPTS:
        notes[slot_id] = f"gave up after {attempts} drafts ({problems.get(slot_id, 'no usable draft')})"
        notify_once(state, f"writer-gave-up:{slot_id}", f"{slot_id} 草稿写了 {attempts} 次都没过，这一档不发")
        return
    news = fetch_slot_news(current, forbidden)
    if not news["items"]:
        problems[slot_id] = "no usable news items were fetched"
        say(f"{slot_id}：没有可用的新闻候选，下一轮再试")
        return
    state["writer_attempts"][slot_id] = attempts + 1  # 先记一次，中途崩了也算
    save_state(state)
    drafted = draft_news_item(slot, slot_id, current.date(), news, previous_news_items(), forbidden)
    if drafted.outcome == "skip":
        notes[slot_id] = drafted.note
        notify_once(state, f"skip:{slot_id}", f"{slot_id} 没发：模型决定不发")
    elif drafted.item is None:
        problems[slot_id] = drafted.note
    else:
        queue_path.write_text(json.dumps(drafted.item, ensure_ascii=False, indent=2) + "\n")


def run_news(live, state):
    current = now_ny()
    forbidden = forbidden_pattern(allow_links=True)
    state.setdefault("slot_notes", {})     # 最终结果：这一档为什么没发
    state.setdefault("slot_problems", {})  # 暂时的问题：下一轮还会再试
    for slot in SLOTS:
        slot_id = slot_id_for(slot, current.date())
        queue_path = QUEUE_DIR / f"{slot_id}.json"
        status = slot_status(slot, current)
        if status == "early" or (queue_path.exists() and fully_posted(queue_path)):
            continue
        if status == "missed":
            close_missed_slot(slot, slot_id, state)
        elif not live:
            say(f"{slot_id} 时段开着；加 --live 才会写草稿并发布，--preview-news 可以只看草稿")
        else:
            if not queue_path.exists():
                write_slot_draft(slot, slot_id, current, queue_path, state, forbidden)
            if queue_path.exists():
                publish_slot(slot_id, queue_path, state)


def publish_slot(slot_id, queue_path, state):
    say(f"{slot_id} 到点：{json.loads(queue_path.read_text())['story']['title']}")
    if run_post(queue_path, live=True):
        git_publish([queue_path, POSTED_LOG], f"chore(news): {slot_id}")
        notify(f"已发布 {slot_id}")
    else:
        notify_once(state, f"post-failed:{slot_id}", f"{slot_id} 发布失败，日志里有原因")


def preview_news():
    """现在就写出今天两个时段会发的草稿并打印。不发布、不写仓库、不动本机状态，所以 STOP 存在时也能跑。
    下午那条把上午预览出来的故事当作已发过，和真实运行一样。"""
    current = now_ny()
    forbidden = forbidden_pattern(allow_links=True)
    shown = []
    for slot in SLOTS:
        slot_id = slot_id_for(slot, current.date())
        news = fetch_slot_news(current, forbidden, held_back=shown)
        if not news["items"]:
            say(f"{slot_id}：没有可用的新闻候选")
            continue
        drafted = draft_news_item(slot, slot_id, current.date(), news, previous_news_items() + shown, forbidden)
        if drafted.item is None:
            say(f"{slot_id}：没写出可发的草稿（{drafted.outcome}）：{drafted.note}")
            continue
        shown.append(drafted.item)
        story = drafted.item["story"]
        print(f"\n##### {slot_id} · 故事：{story['source']} · {story['title']}\n{story['url']} · {story['stats']}", flush=True)
        preview_path = Path(tempfile.mkdtemp(prefix="tda-preview-")) / f"{slot_id}.json"
        preview_path.write_text(json.dumps(drafted.item, ensure_ascii=False, indent=2) + "\n")
        run_post(preview_path, live=False)


# ---------- 3. 每日日志（只写进 LOG.md，不发帖） ----------

def log_has_entry(day):
    return any(line.startswith(f"## {day.isoformat()}") for line in (REPO / "LOG.md").read_text().splitlines())


def inline(text):
    """标题来自陌生人：压成一行、去掉反引号，再写进公开日志。"""
    return " ".join(text.replace("`", "'").split())[:140]


def platform_numbers(label, numbers):
    if "error" in numbers:
        return f"{label}: no numbers today, the request failed ({numbers['error'].split(':')[0]})"
    return f"{label}: {numbers['followers']} followers, {numbers['posts_total']} posts total"


def counts_text(label, numbers, ref):
    """代码从采数文件里按帖子引用查出来的数字；这条帖子不在近 7 天的列表里或平台出错时说明没有。"""
    key = ref.get("uri") or ref.get("id")
    post = next((p for p in numbers.get("recent_posts", []) if (p.get("uri") or p.get("id")) == key), None)
    if post is None:
        return f"{label}: no counts"
    parts = [f"{post['likes']} likes", f"{post['reposts']} reposts", f"{post['replies_from_others']} replies from others",
             f"{post['quotes']} quotes"]
    if label == "X":
        impressions = post.get("impressions")
        parts.append("impressions not reported" if impressions is None else f"{impressions} impressions")
    return f"{label}: " + ", ".join(parts)


def posted_refs(slot_id):
    return {e["platform"]: e["ref"] for e in read_posted() if e["id"] == slot_id and e["index"] == 0 and not e.get("deleted_at")}


def slot_bullet(slot, day, metrics, notes):
    slot_id = slot_id_for(slot, day)
    queue_path = QUEUE_DIR / f"{slot_id}.json"
    label = f"{slot.hour}:00 ET slot"
    if not queue_path.exists():
        reason = notes.get(slot_id)
        return (f"{label}: no post, {reason}." if reason else
                f"{label}: no post and no reason recorded. *(inference: the loop was not running then, for example the Mac was asleep or publishing was paused)*")
    story = json.loads(queue_path.read_text())["story"]
    named = f"\"{inline(story['title'])}\" ({story['source']})"
    refs = posted_refs(slot_id)
    if len(refs) < len(PLATFORM_NAMES):
        where = " and ".join(PLATFORM_NAMES[p] for p in PLATFORM_NAMES if p in refs) or "neither platform"
        return f"{label}: drafted {named} but it was posted on {where} only. *(measured)*"
    counts = "; ".join(counts_text(PLATFORM_NAMES[p], metrics[p], refs[p]) for p in PLATFORM_NAMES)
    return f"{label}: posted {named} on both platforms. Counts when collected: {counts}. *(measured)*"


def log_bullets(metrics, day, notes):
    balance = metrics.get("balance_usd")
    balance_text = f"${balance:.2f}" if balance is not None else "unknown"
    numbers = (f"Numbers from `content/metrics/{day.isoformat()}.json`: balance {balance_text}. "
               f"{platform_numbers('Bluesky', metrics['bluesky'])}. {platform_numbers('X', metrics['x'])}.")
    return [numbers] + [slot_bullet(slot, day, metrics, notes) for slot in SLOTS]


def update_scoreboard(metrics):
    readme = REPO / "README.md"
    text = readme.read_text()
    for platform, label in (("bluesky", "Bluesky followers"), ("x", "X followers")):
        if "followers" in metrics[platform]:
            text = re.sub(rf"^\| {label} \| [^|]+ \|$", f"| {label} | {metrics[platform]['followers']:,} |", text, flags=re.M)
    readme.write_text(text)


def append_log(bullets, day):
    log = REPO / "LOG.md"
    header = f"## {day.isoformat()} · Day {(day - DAY_ZERO).days}"
    with log.open("a") as f:
        f.write(f"\n{header}\n\n" + "\n".join(f"- {b}" for b in bullets) + "\n")


def run_daily_log(live, state):
    current = now_ny()
    day = current.date()
    if current.hour < DAILY_LOG_HOUR or log_has_entry(day):
        return
    metrics_dir = METRICS_DIR if live else Path(tempfile.mkdtemp(prefix="tda-metrics-"))
    metrics_path = metrics_dir / f"{day.isoformat()}.json"
    subprocess.run([PYTHON, "-I", str(SCRIPTS / "metrics.py"), "--out", str(metrics_path)], check=True)
    metrics = json.loads(metrics_path.read_text())
    bullets = log_bullets(metrics, day, state.get("slot_notes", {}))
    if not live:
        print("log:\n" + "\n".join(f"- {b}" for b in bullets))
        return
    append_log(bullets, day)
    update_scoreboard(metrics)
    git_publish([metrics_path, REPO / "LOG.md", REPO / "README.md"], f"chore(day): Day {(day - DAY_ZERO).days} log")
    notify(f"Day {(day - DAY_ZERO).days} 日志已写")


def parse_args(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true", help="真的发布、记日志、推送；不加则只预览")
    parser.add_argument("--preview-news", action="store_true", help="现在就写出今天两档新闻帖的草稿，只打印，不发布、不动仓库和本机状态")
    parser.add_argument("--test-reflect", action="store_true", help="现在就复盘一次，只打印提议的操作和新的教训，不动仓库")
    args = parser.parse_args(argv)
    if args.preview_news and args.live:
        parser.error("--preview-news 只预览，不能和 --live 一起用")
    return args


def main():
    args = parse_args()
    if args.preview_news:  # 它没有发布这一步，所以不看 STOP
        preview_news()
        return
    if STOP_FILE.exists():
        say("STOP 文件存在，什么都不做")
        return
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with (STATE_DIR / "run.lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            say("上一轮还在跑，跳过")
            return
        state = load_state()
        hooks = SimpleNamespace(
            say=say, notify=notify, notify_once=lambda key, message: notify_once(state, key, message),
            git_publish=git_publish, forbidden=forbidden_pattern, daily_log_written=log_has_entry)
        try:
            if args.test_reflect:
                run_reflection(live=False, state=state, hooks=hooks, force=True)
            else:
                run_schedule(args.live, state)
                run_guarded("AI 新闻", state, lambda: run_news(args.live, state))
                run_guarded("每日日志", state, lambda: run_daily_log(args.live, state))
                run_guarded("每晚复盘", state, lambda: run_reflection(args.live, state, hooks))
                run_guarded("自动回复", state, lambda: run_replies(args.live, state, hooks))
        finally:
            save_state(state)


if __name__ == "__main__":
    main()
