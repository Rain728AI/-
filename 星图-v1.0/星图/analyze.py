# -*- coding: utf-8 -*-
"""
分析层：把笔记变成「带出处的判断」。

流程固定五步，不给模型自由发挥的余地：
  1. 抽事实     标题 / 日期 / 字数 / 标签 / 出入链 / 摘要
  2. 算统计     主题频次、停滞天数、中心节点
  3. 编证据池   每篇笔记一个编号 n1..nN，编号由程序分配
  4. 调模型     要求每条结论都引用编号
  5. 校验        引用不存在的编号 → 整条结论丢掉

第 5 步是这套东西可信的全部原因：判断可以错，但不能没有依据。

用法：
    python analyze.py talent            # 长短板
    python analyze.py canvas            # 个人画布
    python analyze.py next              # 下一步
    python analyze.py talent --root D:/笔记
"""

import argparse
import datetime
import json
import os
import re
import sys
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
SECRETS = os.path.join(HERE, "..", "密钥", "API-中转站.md")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

RE_FM = re.compile(r"^---\s*\n(.*?)\n---\s*\n", re.S)
RE_FENCE = re.compile(r"```.*?```", re.S)


# ── API 配置 ────────────────────────────────────────────────
# 密钥文件的位置不写死：程序目录 / 上一级 / 上两级都试。
#   （库搬进 01-星图程序/ 之后，这里原来只找上一级，于是分析一直报"没有找到 key"）
# 一个文件里可以写多条 API，按出现顺序排队；前一条挂了自动换下一条。
SECRET_NAMES = ("API-中转站.md", "API-备用.md")

# 一条 API 写成一行：地址 | key | 模型（可省）| 备注（可省）
RE_PAIR = re.compile(
    r"(https?://[^\s|｜]+?)\s*[|｜]\s*(sk-[A-Za-z0-9_\-]{16,})"
    r"(?:\s*[|｜]\s*([A-Za-z0-9._\-]+))?"
    r"(?:\s*[|｜]\s*([^|\n]*))?")
RE_URL = re.compile(r"https?://[^\s`|)）]+")
RE_KEY = re.compile(r"sk-[A-Za-z0-9_\-]{16,}")


def secret_files():
    out = []
    for r in (HERE, os.path.join(HERE, ".."), os.path.join(HERE, "..", "..")):
        d = os.path.normpath(os.path.join(r, "密钥"))
        for n in SECRET_NAMES:
            p = os.path.join(d, n)
            if os.path.isfile(p) and p not in out:
                out.append(p)
    return out


def read_conf_list():
    """按优先级返回 [(base, key, model 或空串, 备注)]"""
    entries = []
    for p in secret_files():
        try:
            with open(p, encoding="utf-8") as f:
                txt = f.read()
        except OSError:
            continue
        # ① 显式配对的行（地址 | key | 模型 | 备注）排前面
        for m in RE_PAIR.finditer(txt):
            base = m.group(1).rstrip("/")
            if not base.endswith("/v1"):
                base = base + "/v1" if not base.endswith("/v1") else base
            entries.append((base, m.group(2), (m.group(3) or "").strip(),
                            (m.group(4) or "").strip() or os.path.basename(p)))
        if entries:
            continue
        # ② 老格式（表格里一个地址 + 一个 key）：整篇当成一条
        base = ""
        for u in RE_URL.findall(txt):
            if u.rstrip("/").endswith("/v1"):
                base = u.rstrip("/")
                break
        for k in RE_KEY.findall(txt):
            entries.append((base or "https://api.openai-next.com/v1", k, "",
                            os.path.basename(p)))
            break
    env = os.environ.get("OPENAI_API_KEY", "")
    if env and not any(e[1] == env for e in entries):
        entries.append(("https://api.openai-next.com/v1", env, "", "环境变量"))
    # 同一个 key 重复出现时只留第一次
    seen, uniq = set(), []
    for e in entries:
        if e[1] in seen:
            continue
        seen.add(e[1])
        uniq.append(e)
    return uniq


def read_conf():
    """兼容老调用：返回排在最前面的那一条"""
    lst = read_conf_list()
    if not lst:
        return "https://api.openai-next.com/v1", ""
    return lst[0][0], lst[0][1]


def _post(base, key, model, messages, max_tokens, timeout):
    body = json.dumps({
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": 0.4,
    }, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        base + "/chat/completions",
        data=body,
        headers={
            "Authorization": "Bearer " + key,
            "Content-Type": "application/json",
            "User-Agent": UA,
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = json.loads(r.read().decode("utf-8"))
    out = data["choices"][0]["message"]["content"]
    if not out:
        raise RuntimeError("返回为空")
    return out


def call_api(messages, model="gpt-6.2-sol", max_tokens=3000, timeout=180):
    """按顺序试每一条 API；前一条失败（额度用尽 / key 失效 / 超时 / 5xx）就换下一条。
    某条自己写了模型名，就用它自己的（不同服务商的模型名不一样）。"""
    entries = read_conf_list()
    if not entries:
        raise RuntimeError("没有找到 key：请在 密钥/API-中转站.md（或 密钥/API-备用.md）"
                           "里写入，或设环境变量 OPENAI_API_KEY")
    errs = []
    for i, (base, key, m_override, note) in enumerate(entries):
        use = m_override or model
        try:
            return _post(base, key, use, messages, max_tokens, timeout)
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8", "ignore")[:160].replace("\n", " ")
            except Exception:
                pass
            errs.append("%s / %s → HTTP %s %s" % (note, use, e.code, detail))
            if e.code in (400, 413, 422):     # 请求本身有问题，换 key 也没用
                break
        except Exception as e:
            errs.append("%s / %s → %s: %s" % (note, use, type(e).__name__, str(e)[:120]))
        if i + 1 < len(entries):
            sys.stderr.write("[星图] %s 不可用，换下一条：%s\n" % (note, entries[i + 1][3]))
            sys.stderr.flush()
    raise RuntimeError("所有 API 都失败了：\n  " + "\n  ".join(errs))


# ── 一步：抽事实 ────────────────────────────────────────────
def parse_date(fm, fname, mtime):
    for line in fm.splitlines():
        low = line.lower().strip()
        if low.startswith(("date:", "created:", "日期:", "时间:")):
            m = re.search(r"\d{4}-\d{2}-\d{2}", line)
            if m:
                return m.group(0)
    m = re.search(r"(\d{4}-\d{2}-\d{2})", fname)
    if m:
        return m.group(1)
    return datetime.date.fromtimestamp(mtime).isoformat()


def excerpt(body, limit=80):
    t = RE_FENCE.sub(" ", body)
    t = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", t)
    t = re.sub(r"\[\[([^\]\|#]+)(\|[^\]]*)?\]\]", r"\1", t)
    # 去掉标题行，以及"基本只有标签"的行（正文末尾那种 #a #b）
    keep = []
    for ln in t.splitlines():
        if re.match(r"^#+\s+", ln.strip()):
            continue
        rest = re.sub(r"(?<![\w#])#[A-Za-z0-9_\u4e00-\u9fff\-/]{1,24}", "", ln).strip()
        if rest.strip(" -·") == "" and ln.strip():
            continue
        keep.append(ln)
    t = re.sub(r"\s+", " ", "\n".join(keep)).strip()
    return t[:limit]


def collect(root):
    """走一遍库，返回事实列表（编号在下一步分配）"""
    facts = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames
                       if not d.startswith(".") and not d.startswith("_")
                       and d not in {".obsidian", ".git", ".trash",
                                     "node_modules", "__pycache__", "_cache", "web"}]
        rel = os.path.relpath(dirpath, root)
        folder = "未分组" if rel == "." else rel.split(os.sep)[0]
        for fn in filenames:
            if not fn.lower().endswith(".md"):
                continue
            path = os.path.join(dirpath, fn)
            try:
                with open(path, encoding="utf-8", errors="replace") as f:
                    text = f.read()
                mtime = os.path.getmtime(path)
            except Exception:
                continue

            name = os.path.splitext(fn)[0]
            fm = ""
            body = text
            m = RE_FM.match(text)
            if m:
                fm = m.group(1)
                body = text[m.end():]

            h1 = re.search(r"^#\s+(.+)$", body, re.M)
            title = h1.group(1).strip() if h1 else name

            tags = []
            for line in fm.splitlines():
                if line.strip().lower().startswith("tags:"):
                    raw = line.split(":", 1)[1].strip()
                    if raw.startswith("["):
                        tags += [t.strip().strip("\"'") for t in raw.strip("[]").split(",") if t.strip()]
                    else:
                        tags += [t.strip().lstrip("-").strip()
                                 for t in re.split(r"[,\s]+", raw) if t.strip()]
            plain = RE_FENCE.sub("", body)
            for t in re.findall(r"(?<![\w#])#([A-Za-z0-9_\u4e00-\u9fff\-/]{1,24})", plain):
                t = t.strip("./")
                if not t or t in tags:
                    continue
                if re.fullmatch(r"\d+", t) or re.fullmatch(r"[0-9a-fA-F]{6}", t):
                    continue
                tags.append(t)

            links = [x.strip() for x in re.findall(r"\[\[([^\]\|#]+)", body)]

            facts.append({
                "id": name,
                "title": title,
                "folder": folder,
                "date": parse_date(fm, fn, mtime),
                "words": len(re.sub(r"\s", "", RE_FENCE.sub("", body))),
                "tags": tags,
                "links_out": links,
                "links_in": 0,
                "excerpt": excerpt(body),
            })

    # 入链：按标题/id 归一
    by_title = {}
    for f in facts:
        by_title.setdefault(f["title"].lower(), f["id"])
        by_title.setdefault(f["id"].lower(), f["id"])
    for f in facts:
        for t in f["links_out"]:
            tid = by_title.get(t.lower())
            if tid and tid != f["id"]:
                for g in facts:
                    if g["id"] == tid:
                        g["links_in"] += 1
                        break

    facts.sort(key=lambda x: (x["date"], x["title"]))
    return facts


# ── 二步：算统计 ────────────────────────────────────────────
def stats_of(facts):
    today = datetime.date.today()
    tag_count, folder_stat = {}, {}
    for f in facts:
        for t in f["tags"]:
            tag_count[t] = tag_count.get(t, 0) + 1
        fs = folder_stat.setdefault(f["folder"], {"n": 0, "last": f["date"]})
        fs["n"] += 1
        if f["date"] > fs["last"]:
            fs["last"] = f["date"]

    def days_ago(d):
        try:
            return (today - datetime.date.fromisoformat(d)).days
        except Exception:
            return -1

    stalled = []
    for k, v in folder_stat.items():
        d = days_ago(v["last"])
        if d >= 21:
            stalled.append({"folder": k, "notes": v["n"], "last": v["last"], "idle": d})
    stalled.sort(key=lambda x: -x["idle"])

    recent = [f for f in facts if 0 <= days_ago(f["date"]) <= 21]

    top_inlink = sorted(facts, key=lambda x: -x["links_in"])[:5]

    # 两个"写了但没往下走"的指标：短篇、孤立无链
    thin_n = sum(1 for f in facts if f["words"] < 200)
    orphan_n = sum(1 for f in facts if f["links_in"] == 0 and not f["links_out"])

    return {
        "total": len(facts),
        "span": (facts[0]["date"], facts[-1]["date"]) if facts else ("", ""),
        "tag_count": dict(sorted(tag_count.items(), key=lambda x: -x[1])),
        "folder_stat": folder_stat,
        "stalled": stalled,
        "recent_n": len(recent),
        "thin_n": thin_n,
        "orphan_n": orphan_n,
        "top_inlink": [(f["title"], f["links_in"]) for f in top_inlink if f["links_in"] > 0],
        "days_ago": days_ago,
    }


# ── 三步之前的抽样：大库不能全塞给模型 ──────────────────────
def thin(facts, limit=130):
    """库小就全给；库大就每个目录按重要度取几篇代表"""
    if len(facts) <= limit:
        return facts, False
    by_folder = {}
    for f in facts:
        by_folder.setdefault(f["folder"], []).append(f)
    quota = max(3, limit // max(1, len(by_folder)))
    out = []
    for folder, arr in by_folder.items():
        arr.sort(key=lambda x: (-x["links_in"], -x["words"]))
        out.extend(arr[:quota])
    out.sort(key=lambda x: (x["date"], x["title"]))
    return out, True


# ── 三步：编证据池 ──────────────────────────────────────────
def make_pool(facts, limit_excerpt=70):
    pool, valid = [], set()
    for i, f in enumerate(facts, 1):
        nid = "n%d" % i
        valid.add(nid)
        pool.append({
            "n": nid,
            "title": f["title"],
            "folder": f["folder"],
            "date": f["date"],
            "words": f["words"],
            "tags": f["tags"],
            "in": f["links_in"],
            "out": len(f["links_out"]),
            "ex": f["excerpt"][:limit_excerpt],
        })
    return pool, valid

# ── 四步：调模型 ────────────────────────────────────────────
PROMPT_VERSION = 3

COMMON_RULES = """写作规则（违反其中任何一条，这条结论作废重写）：
1. 每一条结论必须带 evidence，evidence 里只能填清单中真实存在的编号（形如 n12）。
2. 没有证据支撑的话一句都不许说。宁可少说，也不许凑数。
3. 不许写通用人格描述。凡换一个人也成立的句子（"你善于思考""你有创造力""你很敏感"），全部删掉。
4. 每一段里至少两条结论要带具体数字（篇数、天数、日期、次数），数字只能来自清单或我给的统计。
5. **主语必须是人，不是事，而且一律用第二人称"你"。** 写你在怎样、因为什么、付出什么、卡在哪；
   不写你该做什么、按什么步骤做、先做哪一件。不许出现"他""她""这个人"。这一条是全部规则里最要紧的。
6. 不许出现这些词：建议、可以试试、不妨、务必、尽快、养成习惯、第一步、下一步、
   建立一套、制定一个、应该先。出现即作废。
7. text 不超过 55 字，why 不超过 55 字。不要"或许""可能""也许"，直接断言。
8. 同一段内不许两条说同一件事。是同一件就合并成一条，证据合并。
9. 只输出 JSON，不要解释文字，不要 markdown 代码块。"""

SCHEMA = """输出格式：
{"headline":"一句话点出这个人最要紧的特征（≤30字，是判断，不是评价）",
 "sections":[{"name":"段落名",
   "claims":[{"text":"结论（≤55字，主语是人）",
              "why":"为什么会这样（≤55字，从证据推出来的机制；推不出就不要这个字段）",
              "turn":"翻转（≤45字，只在段落要求时填：一句能让他重新看自己的话）",
              "evidence":["n3","n17"]}],
   "note":"只在段落允许时用：这一格在笔记里没有痕迹，一句话说明，不写 claims"}]}"""


def prompt_talent(pool, st):
    return f"""你在读一个人的笔记库，判断这个人的**长板与短板**。你写的是这个人，不是他的待办。

判断依据：
- 长板：某一类事反复出现在多篇笔记里、时间跨度长，而且做法具体 → 这是他真在做的事。
- 短板：某类事写过，但超过 21 天没有新记录 → 这是他停下来的事。

统计（可直接引用）：
- 笔记 {st['total']} 篇，{st['span'][0]} 到 {st['span'][1]}
- 最近 21 天有更新：{st['recent_n']} 篇
- 短篇（不足 200 字）：{st['thin_n']} 篇；既没引别人也没被引的孤立笔记：{st['orphan_n']} 篇
- 标签频次：{json.dumps(st['tag_count'], ensure_ascii=False)}
- 各目录篇数与最后更新：{json.dumps(st['folder_stat'], ensure_ascii=False)}
- 停更的目录（超过 21 天没有新笔记）：{json.dumps(st['stalled'], ensure_ascii=False)}
- 停更的主题（按内容分好组后，每组最后一篇的日期）：{json.dumps(st['stalled_topics'], ensure_ascii=False)}
- 抽到的短篇（不足 200 字，共 {st['short_n_all']} 条，这里列 {len(st['short_ids'])} 条）：{json.dumps(st['short_ids'], ensure_ascii=False)}
- 抽到的孤立笔记（不引别人也没被引，共 {st['orphan_n_all']} 条）：{json.dumps(st['orphan_ids'], ensure_ascii=False)}
- 被引用最多的笔记：{json.dumps(st['top_inlink'], ensure_ascii=False)}

笔记清单（编号 | 标题 | 目录 | 日期 | 字数 | 标签 | 入链 | 摘要）：
（全库 {st['total']} 篇，这里给你 {len(pool)} 篇代表；统计数字是全库的，清单是抽样）\n{json.dumps(pool, ensure_ascii=False, separators=(',', ':'))}

任务：四段。
一、「他一直在做的事」4 条：text 写具体做法（带数字），why 写这件事为什么总落在它身上（他具备什么、在回避什么）。
二、「这些事的另一面」3 条：text 写这些做法同时带来了什么代价（时间、精力、被推掉的东西），why 写代价是怎么形成的。这一段不是短板，是长板的背面。每条要填 turn。
三、「停下来这件事」：text 必须说清本来在做什么、哪一天停的、停在什么状态；why 写卡在哪一步。
   证据只能来自「停更的目录」或「停更的主题」，两条都不在的一律不算短板。
   **同一个目录或同一个主题最多出一条**，最多 3 条，不许把一个主题拆成三条。
   判短板有两个方向，挑更有说服力的写：
   (a) 停得更早：这组的停更天数明显大于全库整体的 {st['idle_all']} 天（差 7 天以上才算）
   (b) 写了但没长起来：篇数不少，其中短篇占比高、被引总数低——这组堆了量，没堆出可用的东西
   如果全库整体已经停了 {st['idle_all']} 天，说明你最近没写笔记，不许把这件事算成某一个主题的短板；
   这时候改用 (b)，或者只写一条并点明"全库最近 {st['idle_all']} 天没有新记录"。
四、「停在什么形状上」：只从上面给的「短篇」和「孤立笔记」两个清单里选编号，写两种东西——
   写了很多但没展开的、写了却谁也没连上的。清单为空就跳过这一段。

写"做法"，不写"主题"：
- 错：反复记录季节与迁徙规律。（这是把标题念了一遍）
- 对：同一个地点连去两年，把四季变化认成了可预期的节奏。（这是他在做的事）
- 错：持续积累地点经验。（空）
- 对：经验都落在具体位置上，河湾、芦苇丛、老小区的树，一共 5 处，各有对应做法。

{COMMON_RULES}

{SCHEMA}"""


def prompt_traits(pool, st):
    return f"""你在读一个人的笔记库，要写出**这个人的特质**——不是性格标签，是能看出"他为什么会这样"的结构。

六段，每段 2 条，每条都要填 turn（翻转）。
- text：这条特质具体长什么样，落在什么做法上，带数字。
- why：它从哪来、在替他解决什么、靠什么维持。
- turn：**把两条证据并起来看**，指出它们之间的矛盾、共同点，或他一直没这么看过自己的地方。

turn 的判据（这条最难，仔细写）：
- 错（鸡汤，换谁都成立）：你其实比自己以为的更有力量。
- 错（引导，变成建议）：你可以试着把这种事也说出来。
- 对（并两条证据看矛盾）：你写"想要持续的舒适空间"，同时又记了大量"靠外面一件事才启动"的时刻，这两句不能同时成立。
- 对（指出没命名的东西）：你把这叫"胡思乱想"，但同一件事你在 6 篇里都写成了先看到画面、再补逻辑，那是同一种能力。

六段：
1. 你的主线 —— 这几年他反复在做的其实是同一件事。text 写这条线是什么，why 写这条线按时间是怎么长出来的，
   turn 写他手上真正攒下来、但自己可能没当回事的那个东西（擅长点）
2. 你怎么想事 —— 遇到一件事先看什么、信什么、什么时候才下判断
3. 什么在推着你 —— 什么事让你有劲，什么事让你空转
4. 你怎么跟人相处 —— 靠近还是退开、给还是等、期待落空时怎么处理
5. 你怎么对待自己 —— 要求、审视、允许，以及什么时候会透支
6. 你身上互相打架的两面 —— 同一特质的正反，或两股方向相反的力

统计（可直接引用）：
- 笔记 {st['total']} 篇，{st['span'][0]} 到 {st['span'][1]}
- 最近 21 天有更新：{st['recent_n']} 篇
- 短篇（不足 200 字）：{st['thin_n']} 篇；孤立笔记：{st['orphan_n']} 篇
- 标签频次：{json.dumps(st['tag_count'], ensure_ascii=False)}
- 各目录篇数与最后更新：{json.dumps(st['folder_stat'], ensure_ascii=False)}
- 被引用最多的笔记：{json.dumps(st['top_inlink'], ensure_ascii=False)}

笔记清单（编号 | 标题 | 目录 | 日期 | 字数 | 标签 | 入链 | 摘要）：
（全库 {st['total']} 篇，这里给你 {len(pool)} 篇代表；统计数字是全库的，清单是抽样）\n{json.dumps(pool, ensure_ascii=False, separators=(',', ':'))}

两段必须区分开：第 4 段写"他对自己"，第 6 段写"他自己内部打架的地方"。不许把第 4 段换个说法放进第 6 段。

{COMMON_RULES}

{SCHEMA}"""


def prompt_next(pool, st):
    return f"""你在读一个人的笔记库，判断**这个人正在往哪走**。

这不是待办清单。不许给建议、不许排优先级、不许写"接下来该做 X"。
你要说的是：照他现在的走法，什么在变重、什么在退场、哪两股力在互相拉扯、哪里会先撑不住。

四段，每段 2 条：
一、「正在变重的东西」——最近写得更密、更长、被引更多的那类事
二、「正在退场的东西」——早期写得多，最近 21 天里不见了的那类事
三、「同时存在的两股反向力」——两类事都在写，但做法互相拆台（做了 A 就做不成 B）。每条要填 turn：这两股力各自在满足他什么。
四、「先绷不住的地方」——成本端（时间、精力、注意力、关系）最先到极限的那一处

判断只能靠时间和密度，不许靠印象：
- 变重：近期出现频次、字数、入链都在上升
- 退场：早期密集、近期为零
- 拉扯：两类事同时有记录，且记录里明说过"这样就没法那样"

统计（可直接引用）：
- 笔记 {st['total']} 篇，{st['span'][0]} 到 {st['span'][1]}
- 最近 21 天有更新：{st['recent_n']} 篇
- 短篇（不足 200 字）：{st['thin_n']} 篇；孤立笔记：{st['orphan_n']} 篇
- 停滞目录：{json.dumps(st['stalled'], ensure_ascii=False)}
- 标签频次：{json.dumps(st['tag_count'], ensure_ascii=False)}
- 各目录篇数与最后更新：{json.dumps(st['folder_stat'], ensure_ascii=False)}

笔记清单（编号 | 标题 | 目录 | 日期 | 字数 | 标签 | 入链 | 摘要）：
（全库 {st['total']} 篇，这里给你 {len(pool)} 篇代表；统计数字是全库的，清单是抽样）\n{json.dumps(pool, ensure_ascii=False, separators=(',', ':'))}

每一条都要能过这个检验：
- 不合格（对事，可以派给任何人去做）：先把复盘流程跑起来。
- 合格（对人，讲他正在怎么走）：事情只有被说出来的那一刻才真正开始，所以他记的全是"说出口"的时刻。
凡是能变成一句"你去做 X"的结论，都是对事，重写。

{COMMON_RULES}

{SCHEMA}"""


PROMPTS = {"talent": prompt_talent, "canvas": prompt_traits, "next": prompt_next}


# ── 五步：校验 ──────────────────────────────────────────────
# "对人不对事"的硬闸：结论里出现这些词，说明写成建议了，整条删
RE_ADVICE = re.compile(r"建议|可以试|不妨|务必|尽快|养成习惯|第一步|下一步|建立一套|制定一个|应该先")


def second_person(s):
    """兜底：模型偶尔会把笔记主人写成"他"。换成"你"，但保护"他者""他们"这类词。"""
    if not s:
        return s
    for i, k in enumerate(("他们", "他人", "其他", "他者")):
        s = s.replace(k, chr(1 + i))
    s = s.replace("他", "你")
    for i, k in enumerate(("他们", "他人", "其他", "他者")):
        s = s.replace(chr(1 + i), k)
    return s


def verify(raw, valid, pool_by_n, kind, stalled_folders=None, stalled_topic_ids=None,
           topic_idle=None, folder_idle=None, idle_all=-1):
    """把模型输出变成可信结构：无效引用整条删；写成建议的整条删；短板必须在停滞目录里"""
    try:
        obj = json.loads(raw.strip().strip("`").replace("json\n", "", 1))
    except Exception:
        m = re.search(r"\{[\s\S]*\}", raw)
        if not m:
            raise ValueError("模型没有返回 JSON")
        obj = json.loads(m.group(0))

    dropped = []
    sections = []
    for sec in obj.get("sections", []):
        name = second_person(str(sec.get("name", "")).strip())
        # 只有"短板 / 停下来的事"这一段受停滞目录约束；"停在什么形状上"不受
        is_weak = ("短" in name and "板" in name) or ("停下来" in name)
        claims = []
        for c in sec.get("claims", []):
            text = second_person((c.get("text") or "").strip())
            if not text:
                continue
            if RE_ADVICE.search(text):
                dropped.append(text + "（写成了建议）")
                continue
            ev = [e for e in (c.get("evidence") or []) if isinstance(e, str) and e in valid]
            if not ev:
                dropped.append(text)
                continue
            # 长短板里的"短板"段：证据必须落在统计认定的停滞目录里
            # 短板必须"停得比全库更早"：至少比整体多停 7 天，否则只是整体没写，不算某块的短板
            if kind == "talent" and is_weak:
                ok = False
                for e in ev:
                    p = pool_by_n[e]
                    stops = [folder_idle.get(p["folder"], -1) if folder_idle else -1,
                             (topic_idle or {}).get(p["id"], -1)]
                    if max(stops) - max(idle_all, 0) >= 7:
                        ok = True
                        break
                if not ok:
                    dropped.append(text + "（只是整体没写，不算这块的短板）")
                    continue
            item = {
                "text": text,
                "evidence": [
                    {"n": e, "id": pool_by_n[e]["id"],
                     "title": pool_by_n[e]["title"], "date": pool_by_n[e]["date"]}
                    for e in ev[:4]
                ],
            }
            why = second_person((c.get("why") or "").strip())
            if why:
                item["why"] = why
            turn = second_person((c.get("turn") or "").strip())
            if turn and not RE_ADVICE.search(turn):
                item["turn"] = turn
            claims.append(item)

        note = (sec.get("note") or "").strip()
        if claims or note:
            s = {"name": name, "claims": claims}
            if note and not claims:
                s["note"] = note
            sections.append(s)

    return {
        "kind": kind,
        "v": PROMPT_VERSION,
        "headline": second_person((obj.get("headline") or "").strip()),
        "sections": sections,
        "dropped": dropped,
        "checked": True,
    }


def topic_stats(root, facts, sample):
    """按 AI 分好的主题算「最后一次更新」。目录只有两个，主题才有十来个，停更看得清。"""
    base = os.path.basename(os.path.normpath(root))
    fp = os.path.join(HERE, "_cache", "clusters-%s.json" % base)
    if not os.path.isfile(fp):
        return []
    try:
        with open(fp, encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return []
    today = datetime.date.today()
    by_id = {f["id"]: f for f in facts}
    kept = {f["id"] for f in sample}
    out = []
    for c in data.get("clusters") or []:
        ms = [by_id[m] for m in (c.get("members") or []) if m in by_id]
        if not ms:
            continue
        last = max(m["date"] for m in ms)
        try:
            idle = (today - datetime.date.fromisoformat(last)).days
        except Exception:
            idle = -1
        out.append({
            "topic": c.get("name", ""), "n": len(ms), "last": last, "idle": idle,
            "ids": [m["id"] for m in ms],
            "in_sample": sum(1 for m in ms if m["id"] in kept),
            "short": sum(1 for m in ms if m["words"] < 200),
            "inlink": sum(m["links_in"] for m in ms),
        })
    out.sort(key=lambda x: -x["idle"])
    return out


def analyze(root, kind="talent", model="gpt-6.2-sol"):
    facts = collect(root)
    if not facts:
        raise ValueError("这个目录里没有 .md 笔记")
    st = stats_of(facts)          # 统计永远用全量，抽样只影响给模型看的清单
    sample, sampled = thin(facts)
    pool, valid = make_pool(sample)
    pool_by_n = {p["n"]: dict(p, id=sample[i]["id"]) for i, p in enumerate(pool)}
    st["sampled"] = sampled
    st["shown"] = len(sample)

    # 池内可引用的短篇 / 孤立笔记（只列有编号的，模型才能引用）
    st["short_n_all"] = sum(1 for p in pool if p["words"] < 200)
    st["orphan_n_all"] = sum(1 for p in pool if p["in"] == 0 and p["out"] == 0)
    st["short_ids"] = ["%s %s" % (p["n"], p["title"][:16]) for p in pool if p["words"] < 200][:25]
    st["orphan_ids"] = ["%s %s" % (p["n"], p["title"][:16]) for p in pool
                        if p["in"] == 0 and p["out"] == 0][:25]

    topics = topic_stats(root, facts, sample)
    stalled_topics = [t for t in topics if t["idle"] >= 21 and t["in_sample"] > 0]
    st["idle_all"] = st["days_ago"](st["span"][1]) if st["span"][1] else -1
    st["stalled_topics"] = [{"主题": t["topic"], "篇数": t["n"], "最后一篇": t["last"],
                             "停了": "%d 天" % t["idle"],
                             "其中短篇": t["short"], "被引总数": t["inlink"]}
                            for t in stalled_topics[:5]]
    st["topic_all_n"] = len(topics)
    stalled_topic_ids = set()
    for t in stalled_topics:
        stalled_topic_ids |= set(t["ids"])

    raw = call_api([
        {"role": "system", "content": "你是一个严格的观察者。你只根据给定材料下判断，从不编造，也从不给建议。"},
        {"role": "user", "content": PROMPTS[kind](pool, st)},
    ], model=model, max_tokens=7000)

    stalled_folders = {s["folder"] for s in st["stalled"]}
    folder_idle = {k: st["days_ago"](v["last"]) for k, v in st["folder_stat"].items()}
    topic_idle = {}
    for t in topics:
        for i in t["ids"]:
            topic_idle[i] = t["idle"]
    out = verify(raw, valid, pool_by_n, kind, stalled_folders, stalled_topic_ids,
                 topic_idle, folder_idle, st.get("idle_all", -1))
    out["idle_all"] = st.get("idle_all", -1)
    out["model"] = model
    out["notes"] = st["total"]
    out["span"] = st["span"]
    out["stalled"] = st["stalled"]
    out["stalled_topics"] = st["stalled_topics"]
    out["raw"] = raw if not out["sections"] else None
    return out


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("kind", nargs="?", default="talent",
                    choices=["talent", "canvas", "next"])
    ap.add_argument("--root", default=os.path.join(HERE, "demo-notes"))
    ap.add_argument("--model", default="gpt-6.2-sol")
    ap.add_argument("--save", action="store_true", help="落盘到 _cache/，网页直接复用，不重复花钱")
    args = ap.parse_args()

    root = os.path.abspath(args.root)
    res = analyze(root, args.kind, args.model)
    if args.save:
        os.makedirs(os.path.join(HERE, "_cache"), exist_ok=True)
        fp = os.path.join(HERE, "_cache", "analyze-%s-%s-v%d.json"
                          % (os.path.basename(root), args.kind, PROMPT_VERSION))
        with open(fp, "w", encoding="utf-8") as f:
            json.dump(res, f, ensure_ascii=False)
        print(json.dumps({"saved": fp, "sections": len(res["sections"]),
                          "claims": sum(len(s["claims"]) for s in res["sections"]),
                          "dropped": len(res.get("dropped") or [])},
                         ensure_ascii=False, indent=1))
    else:
        print(json.dumps(res, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
