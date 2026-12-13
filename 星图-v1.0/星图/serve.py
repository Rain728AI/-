"""
本地小程序：读一个笔记文件夹，把图数据交给网页。
只用 Python 标准库，不需要 pip install。

用法：
    python serve.py                    读 demo-notes
    python serve.py --root "D:/笔记"    读你自己的库
    python serve.py --port 8777

启动后浏览器打开 http://127.0.0.1:8777
"""

import argparse
import hashlib
import http.server
import json
import os
import re
import signal
import socket
import sys
import time
import threading
import time
import urllib.parse
import webbrowser

HERE = os.path.dirname(os.path.abspath(__file__))
WEB = os.path.join(HERE, "web")

SKIP_DIRS = {".obsidian", ".git", ".trash", "node_modules", "__pycache__", "_cache", "web"}

RE_FM = re.compile(r"^---\s*\n(.*?)\n---\s*\n", re.S)
RE_TAG_INLINE = re.compile(r"(?<![\w#])#([A-Za-z0-9_\u4e00-\u9fff\-/]{1,24})")
RE_LINK = re.compile(r"\[\[([^\]\|#]+)")
RE_H1 = re.compile(r"^#\s+(.+)$", re.M)
RE_FENCE = re.compile(r"```.*?```", re.S)


def parse_note(path, rel_dir):
    with open(path, encoding="utf-8", errors="replace") as f:
        text = f.read()

    name = os.path.splitext(os.path.basename(path))[0]
    tags = []
    body = text

    m = RE_FM.match(text)
    if m:
        for line in m.group(1).splitlines():
            if line.strip().lower().startswith("tags:"):
                raw = line.split(":", 1)[1].strip()
                if raw.startswith("["):
                    tags += [t.strip().strip("\"'") for t in raw.strip("[]").split(",") if t.strip()]
                else:
                    tags += [t.strip().lstrip("-").strip() for t in re.split(r"[,\s]+", raw) if t.strip()]
        body = text[m.end():]

    # 代码块里的 # 不算标签
    plain = RE_FENCE.sub("", body)

    for t in RE_TAG_INLINE.findall(plain):
        t = t.strip("./")
        if not t or t in tags:
            continue
        # 纯数字和十六进制色值不是标签（正文里的 #1、#7c4908 会被误认）
        if re.fullmatch(r"\d+", t) or re.fullmatch(r"[0-9a-fA-F]{6}", t):
            continue
        tags.append(t)

    links = [x.strip() for x in RE_LINK.findall(body)]

    h1 = RE_H1.search(body)
    title = h1.group(1).strip() if h1 else name

    words = len(re.sub(r"\s", "", RE_FENCE.sub("", body)))

    return {
        "id": name,
        "title": title,
        "tags": tags,
        "links": links,
        "words": words,
        "folder": os.path.basename(rel_dir) or "",
        "path": path,
    }


def build_graph(root, per_group=None):
    notes = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames
                       if d not in SKIP_DIRS and not d.startswith(".") and not d.startswith("_")]
        rel = os.path.relpath(dirpath, root)
        folder = "未分组" if rel == "." else rel.split(os.sep)[0]
        for fn in filenames:
            if fn.lower().endswith(".md"):
                p = os.path.join(dirpath, fn)
                try:
                    n = parse_note(p, dirpath)
                    n["folder"] = folder
                    n["path"] = p
                    notes.append(n)
                except Exception as e:
                    print("跳过 %s: %s" % (fn, e), file=sys.stderr)

    by_title = {}
    for n in notes:
        by_title.setdefault(n["title"].lower(), n["id"])
        by_title.setdefault(n["id"].lower(), n["id"])

    seen = set()
    edges = []
    for n in notes:
        for target in n["links"]:
            tid = by_title.get(target.lower())
            if not tid or tid == n["id"]:
                continue
            key = tuple(sorted((n["id"], tid)))
            if key in seen:
                continue
            seen.add(key)
            edges.append({"source": n["id"], "target": tid, "type": "link"})

    # ── 语义相似：只用来影响布局，不在图上画线（线条多了会乱） ──
    try:
        import relations
        texts = []
        for n in notes:
            try:
                with open(n["path"], encoding="utf-8", errors="replace") as f:
                    texts.append(f.read()[:1500])
            except Exception:
                texts.append(n["title"])
        vecs = relations.tfidf(texts)
        idx_of = {n["id"]: i for i, n in enumerate(notes)}
        link_pairs = seen
        sim_n = 0
        for i, j, s in relations.pairs(vecs, top_k=3, min_sim=0.16):
            a, b = notes[i]["id"], notes[j]["id"]
            if (a, b) in link_pairs:
                continue
            edges.append({"source": a, "target": b, "type": "sim", "w": s})
            sim_n += 1
    except Exception as e:
        print("语义相似跳过：%s" % e, file=sys.stderr)

    tag_count = {}
    for n in notes:
        for t in n["tags"]:
            tag_count[t] = tag_count.get(t, 0) + 1
    main_tags = {t for t, c in tag_count.items() if c >= 2}

    # ── 分组：优先用 AI 分类缓存，没有就退回文件夹 ──
    cl = clusters_of(root)
    by_cluster = (cl or {}).get("by_id") or {}
    have_cluster = bool(by_cluster)

    nodes = []
    for n in notes:
        if have_cluster:
            group = by_cluster.get(n["id"], "未分类")
        else:
            group = n["folder"]
            if group == "未分组":
                group = n["tags"][0] if n["tags"] else "未分组"
        nodes.append({
            "id": n["id"],
            "title": n["title"],
            "tags": n["tags"],
            "words": n["words"],
            "group": group,
            "folder": n["folder"],
        })

    # 组按人数降序（大星座排在前面）
    cnt = {}
    for x in nodes:
        cnt[x["group"]] = cnt.get(x["group"], 0) + 1
    groups = sorted(cnt, key=lambda g: (-cnt[g], g))
    total = len(nodes)

    # 大库保护（默认关掉：现在按 AI 分类走，全量上星图）
    if per_group and total > per_group * len(groups):
        indeg = {}
        for e in edges:
            indeg[e["target"]] = indeg.get(e["target"], 0) + 1
        by_g = {}
        for n in nodes:
            by_g.setdefault(n["group"], []).append(n)
        keep = set()
        for g, arr in by_g.items():
            arr.sort(key=lambda x: -(indeg.get(x["id"], 0) * 200 + x["words"]))
            for n in arr[:per_group]:
                keep.add(n["id"])
        nodes = [n for n in nodes if n["id"] in keep]
        edges = [e for e in edges
                 if e["source"] in keep and e["target"] in keep]

    return {"nodes": nodes, "edges": edges, "groups": groups,
            "root": root, "total": total, "clustered": have_cluster}


NOTES_CACHE = {"root": None, "by_id": {}}

# 星图自己的身份标记：新窗口靠它认出"端口上那个是上次没关的星图"，然后把它关掉
APP_ID = "xingtu"
BUILD = "2026-12-10-t9"


def lib_name(root):
    """在启动器的 libraries.json 里按路径找库名；找不到就退回文件夹名。"""
    try:
        with open(os.path.join(HERE, "libraries.json"), encoding="utf-8") as f:
            libs = json.load(f).get("libraries", [])
        want = os.path.normcase(os.path.normpath(os.path.abspath(root)))
        for it in libs:
            if os.path.normcase(os.path.normpath(os.path.abspath(it.get("root", "")))) == want:
                return it.get("name", "")
    except Exception:
        pass
    return os.path.basename(os.path.normpath(root))

# 分析结果缓存：同一个库同一类分析不重复花钱。落盘，重启也在。
CACHE_DIR = os.path.join(HERE, "_cache")
ANALYZE_MEM = {}

GRAPH_CACHE = {"key": None, "data": None, "t": 0.0}

# 问答：笔记只在第一次进页面时读一遍；同一问题问第二次直接给缓存
ASK_NOTES = {"root": None, "notes": []}
QA_CACHE = {}


def auto_title(d):
    """标题留空 → AI 按正文起短标题（≤8字、直白）；任何失败都有本地兜底。"""
    text = str(d.get("text") or "").strip()
    if not text and d.get("items"):
        text = "；".join((str(x.get("q", "")) + " " + str(x.get("a", ""))[:200]).strip()
                        for x in d["items"][:2])
    if not text:
        return "无题 " + time.strftime("%H-%M")
    try:
        import analyze as az
        t = az.call_api([{"role": "user", "content":
            "给下面这段笔记起一个简短标题：8字以内，直接说写的是什么，不用比喻不加标点，只输出标题本身。\n\n"
            + text[:800]}], max_tokens=40, timeout=25).strip()
        t = re.sub(r'[\\/:*?"<>|\r\n\t#。，、]+', " ", t).strip()[:20]
        if t:
            return t
    except Exception:
        pass
    first = re.split(r"[。！？!?\n]", text, maxsplit=1)[0].strip()
    return first[:16] if first else "无题 " + time.strftime("%H-%M")


def graph_sig(root):
    """星图缓存的签名：库路径 + 分类文件修改时间。分类一变就重算。"""
    fp = os.path.join(CACHE_DIR, "clusters-%s.json"
                      % os.path.basename(os.path.normpath(root)))
    try:
        return (root, os.path.getmtime(fp))
    except OSError:
        return (root, 0.0)


def get_graph(root):
    """所有接口共用同一份图缓存，避免种子、相邻篇、问答各自重扫整个库。"""
    key = graph_sig(root)
    if (GRAPH_CACHE["data"] and GRAPH_CACHE["key"] == key
            and time.time() - GRAPH_CACHE["t"] < 30):
        return GRAPH_CACHE["data"]
    data = build_graph(root)
    GRAPH_CACHE.update(key=key, data=data, t=time.time())
    return data


def clusters_of(root):
    """只读 AI 分类缓存。这里绝不调模型——打开页面不该产生费用。"""
    base = os.path.basename(os.path.normpath(root))
    fp = os.path.join(CACHE_DIR, "clusters-%s.json" % base)
    if not os.path.isfile(fp):
        return None
    try:
        with open(fp, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def analyze_cached(root, kind, force=False):
    import analyze as az

    key = "%s|%s|v%d" % (os.path.basename(root), kind, az.PROMPT_VERSION)
    if not force and key in ANALYZE_MEM:
        return ANALYZE_MEM[key]

    os.makedirs(CACHE_DIR, exist_ok=True)
    # 文件名带提示词版本：改了提示词就自然不吃旧缓存
    fp = os.path.join(CACHE_DIR, "analyze-%s-%s-v%d.json"
                      % (os.path.basename(root), kind, az.PROMPT_VERSION))
    if not force and os.path.isfile(fp):
        try:
            with open(fp, encoding="utf-8") as f:
                data = json.load(f)
            ANALYZE_MEM[key] = data
            return data
        except Exception:
            pass

    data = az.analyze(root, kind)
    data["cached"] = False
    ANALYZE_MEM[key] = data
    try:
        with open(fp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
    except Exception:
        pass
    return data


def load_notes(root):
    by_id = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames
                       if d not in SKIP_DIRS and not d.startswith(".") and not d.startswith("_")]
        for fn in filenames:
            if fn.lower().endswith(".md"):
                try:
                    n = parse_note(os.path.join(dirpath, fn), dirpath)
                    by_id[n["id"]] = n
                except Exception:
                    pass
    return by_id


BUILTIN_CHAINS = [
    {"name": "职业匹配", "steps": [
        "我一直在反复做的事情有哪些？",
        "这些反复做的事，说明我喜欢或擅长什么？",
        "基于这些特质，我可能适合什么方向或职业？",
        "结合我的其他特质，这些方向里哪些是我真正想做的，哪些可能不是？",
    ]},
    {"name": "模式挖掘", "steps": [
        "我最近反复记录的主题是什么？",
        "这些主题背后，我真正共同关心的问题是什么？",
        "这个问题最早是从什么时候、哪篇开始的？",
        "我现在给出的答案，和最早比，变了吗？",
    ]},
    {"name": "自我轮廓", "steps": [
        "哪些时刻我做事最顺、最不费劲？",
        "这些时刻有什么共同点？",
        "这个共同点说明我在乎什么？",
    ]},
]

GUIDE_QUESTIONS = [
    "最近一次让你忘记时间的事是什么？",
    "最近有什么事发过后你一直反复想起？",
    "你最近一次向别人极力推荐的是什么？",
    "有什么东西你收藏了很多却从不嫌多？",
    "最近哪件事做完你觉得不像平时的自己，但感觉不错？",
    "别人最常因为什么来找你帮忙？",
    "你最近一次生气或烦躁是因为什么被阻碍了？",
    "如果现在有一整天空出来，你上一次真的这么过的时候做了什么？",
    "有什么技能你是自学的、没人逼你？",
    "最近你解决了哪个原本觉得麻烦的问题？怎么解决的？",
]

CHAINS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "chains.json")

# ── 问题库与问答历史（2026-12-10）────────────────────────────────
# 三件事必须分开，别混成一个：
#   · 问答历史：每问完一次自动留一份，用来在同一片星空里复原那一刻 —— 工具自己的记事本
#   · 记录：使用者点「记录」才写，落 记录/ 的 md 暂存区 —— 手动留底
#   · 入库：使用者点「入库」才写，落 笔记库/星图生成/ —— 变成笔记库里的一颗新星
QFILE = os.path.join(HERE, "问题库.json")
HIST_ROOT = os.path.join(HERE, "问答历史")
QB_CACHE = {"t": 0.0, "data": None}


def load_qbank():
    """问题库只在文件改动后重读。改 问题库.json 不必重启。"""
    try:
        t = os.path.getmtime(QFILE)
    except OSError:
        return {"cats": []}
    if QB_CACHE["data"] and QB_CACHE["t"] == t:
        return QB_CACHE["data"]
    try:
        with open(QFILE, encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        d = {"cats": []}
    QB_CACHE.update(t=t, data=d)
    return d


def norm_q(s):
    """判断是不是同一个问题：只留字，去空白与标点。不许模糊匹配 —— 近似会认错人。"""
    return re.sub(r"[\s，。？！、；：「」『』（）()\"'.,?!;:~·\-—…]+", "",
                  str(s or "")).lower()


def hist_dir(root):
    # 按库分：同一个问题在不同库里答案不一样，历史不能混
    d = os.path.join(HIST_ROOT, os.path.basename(os.path.normpath(root)))
    os.makedirs(d, exist_ok=True)
    return d


def hist_list(root, limit=300):
    """只读每条的小头，不读整份答案 —— 列表要快。"""
    d = hist_dir(root)
    out = []
    try:
        names = os.listdir(d)
    except OSError:
        return out
    for fn in names:
        if not fn.endswith(".json"):
            continue
        try:
            with open(os.path.join(d, fn), encoding="utf-8") as f:
                r = json.load(f)
        except Exception:
            continue
        out.append({
            "id": fn[:-5],
            "q": r.get("q", ""),
            "at": r.get("at", ""),
            "n_notes": r.get("n_notes", 0),
            "n_cited": len(r.get("cited") or []),
            "n_ans": len(r.get("answer") or []),
            "g": r.get("g", ""),
            "anchor": r.get("n", ""),
            "chain": r.get("chain") or {},
        })
    out.sort(key=lambda x: x["at"], reverse=True)
    return out[:limit]


def hist_save(root, rec):
    d = hist_dir(root)
    rec["at"] = time.strftime("%Y-%m-%d %H:%M")
    stem = time.strftime("%Y-%m-%d %H%M")
    tag = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", str(rec.get("q") or ""))[:18].strip()
    fn = ("%s %s" % (stem, tag)).strip()
    fp = os.path.join(d, fn + ".json")
    i = 1
    while os.path.exists(fp):
        i += 1
        fp = os.path.join(d, "%s-%d.json" % (fn, i))
    with open(fp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(rec, f, ensure_ascii=False, indent=1)
    return os.path.splitext(os.path.basename(fp))[0]


def hist_find(root, q, g, anchor, fresh=False):
    """同问句 + 同范围 → 上次那份。库变大了不自动作废，交给前端标「那时的答案」让使用者选重答。"""
    if fresh:
        return None
    nq = norm_q(q)
    for it in hist_list(root, 800):
        if norm_q(it["q"]) != nq:
            continue
        if (it.get("g") or "") != (g or "") or (it.get("anchor") or "") != (anchor or ""):
            continue
        return it
    return None


def hist_load(root, hid):
    fp = os.path.join(hist_dir(root), hid + ".json")
    with open(fp, encoding="utf-8") as f:
        return json.load(f)


# ── 按库现场生成问题（2026-12-10 二轮）──────────────────────────
# 规则题是"不看库也能问"的，所以问久了会觉得空。这里让模型先读库的
# 主题与标题，再出贴着这个库的问句。只在用户按「生成」时才花钱，
# 结果按库指纹落盘：库没变就直接给上次那份。
SEEDGEN_SYS = u"""你在给一个私人笔记库出题：出"使用者想问自己的问题"。

这些问题的用途：使用者点一条，系统会去库里检索相关笔记，逐字引原文来回答。
所以问题必须落在库里真实存在的内容上，而不是泛泛的自我反思。

硬要求：
1. 每条都要用库里真实出现的主题名、概念或标题里的说法。禁止"你的笔记""这些内容""我的记录""我写的东西"这类泛指。
2. 一次只问一件事。不要用"并且／同时／以及"把两件事叠进一句。
3. 不要假设库里没有的东西：不知道使用者有什么目标、敬佩谁、在做什么工作，就不要问这些。
4. 不要和"已经问过"重复，同义也算重复。
5. 正好 9 条，九类各 1 条，op 只能取这九个词：
   主线（使用者反复在追什么）· 盘点（哪块成形、哪块只是开头）· 迁移（这个主题的办法能不能解释那个主题）·
   连接（两篇是不是在说同一件事）· 演变（哪个结论被改写或推翻）· 反证（哪篇不符合使用者对自己的描述）·
   特质（使用者是个什么样的人）· 当下（悬着的事，过去有没有类似处境）· 追问（更根本的那一问）
6. 每条 12~34 字，是一个以问号结尾的问句。不要用"请""帮我""分析一下"这类指令语气。
7. 主题名直接嵌进句子，不要用引号包起来。"「A」和「B」在说同一件事吗" 读起来像在报菜名；
   写成 "A 和 B 在说同一件事吗"。标题本身已带书名号或引号的，保持原样。

输出严格 JSON，不要代码围栏，不要解释：
{"seeds":[{"op":"主线","q":"……"}]}"""


SEEDGEN_VER = "g2"   # 改了 SEEDGEN_SYS 就 +1：让旧缓存的题自然作废


def seed_fp(gd):
    """库的指纹：篇数 + 每篇的 主题/标题。少一篇、多一篇、重分类，指纹都会变。"""
    sig = "|".join(sorted("%s\t%s" % (n.get("group") or "", n.get("title") or "")
                          for n in (gd.get("nodes") or [])))
    sig = "%d|%s" % (gd.get("total") or 0, sig)
    return hashlib.md5(sig.encode("utf-8")).hexdigest()[:12] + "-" + SEEDGEN_VER


def seeds_gen_file(root):
    base = re.sub(r'[\\/:*?"<>|]+', "_",
                  os.path.basename(os.path.normpath(root)) or "lib")
    return os.path.join(CACHE_DIR, "seeds-gen-%s.json" % base)


def seeds_generate(root, gd, force=False):
    """按库现场生成 9 条问句。库没变就复用上次那份 —— 打开页面不该花钱。"""
    total = gd.get("total") or 0
    if not total:
        return {"seeds": [], "fp": "", "n_notes": 0, "cached": False}
    fp = seed_fp(gd)
    f = seeds_gen_file(root)
    if not force and os.path.isfile(f):
        try:
            with io.open(f, encoding="utf-8") as fh:
                old = json.load(fh)
            if old.get("fp") == fp and (old.get("seeds") or []):
                return {"seeds": old["seeds"], "fp": fp, "n_notes": total,
                        "cached": True, "at": old.get("at", "")}
        except Exception:
            pass

    # 给模型看的只有：主题名 + 每组标题样本 + 已问过的问题。
    # 不给正文 —— 这一步是"出题"，不是"答题"，看得太多反而会更泛。
    by_g = {}
    for n in gd.get("nodes") or []:
        by_g.setdefault(n.get("group") or "未分类", []).append(n.get("title") or "")
    brief = []
    for g in (gd.get("groups") or list(by_g)):
        ts = [t for t in (by_g.get(g) or []) if t]
        if ts:
            brief.append({"主题": g, "篇数": len(ts), "标题": ts[:10]})
    asked = [it["q"] for it in hist_list(root, 60) if it.get("q")]

    import analyze as AZ
    msg = [
        {"role": "system", "content": SEEDGEN_SYS},
        {"role": "user", "content": json.dumps({
            "库名": lib_name(root),
            "篇数": total,
            "主题与标题": brief,
            "已经问过": asked[-24:],
        }, ensure_ascii=False)},
    ]
    raw = AZ.call_api(msg, max_tokens=1800, timeout=120)
    m = re.search(r"\{.*\}", raw or "", re.S)
    data = None
    if m:
        try:
            data = json.loads(m.group(0))
        except Exception:
            data = None
    if not data or not (data.get("seeds") or []):
        raise RuntimeError("模型没给出可用问题：%s" % (raw or "")[:180])

    seen = set(norm_q(x) for x in asked)
    out = []
    for it in (data.get("seeds") or []):
        if not isinstance(it, dict):
            continue
        q = str(it.get("q") or "").strip().strip(u"「」\"' ")
        op = str(it.get("op") or "").strip()
        if not q or not op:
            continue
        if len(q) < 8 or len(q) > 60:
            continue
        k = norm_q(q)
        if not k or k in seen:
            continue
        seen.add(k)
        out.append({"op": op[:4], "q": q})
        if len(out) >= 9:
            break
    if not out:
        raise RuntimeError("模型给的题都不能用（太短、太长或与已问重复）")

    at = time.strftime("%Y-%m-%d %H:%M")
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        with io.open(f, "w", encoding="utf-8", newline="\n") as fh:
            json.dump({"fp": fp, "at": at, "n_notes": total, "seeds": out},
                      fh, ensure_ascii=False, indent=1)
    except Exception:
        pass
    return {"seeds": out, "fp": fp, "n_notes": total, "cached": False, "at": at}


def load_chains():
    saved = []
    try:
        with open(CHAINS_FILE, encoding="utf-8") as f:
            saved = json.load(f)
    except Exception:
        saved = []
    return {"builtin": BUILTIN_CHAINS, "saved": saved}


def save_chain(name, steps):
    chains = load_chains()["saved"]
    chains.append({"name": name, "steps": steps})
    with open(CHAINS_FILE, "w", encoding="utf-8", newline="\n") as f:
        json.dump(chains, f, ensure_ascii=False, indent=1)


def invalidate_caches():
    """笔记内容变了：图缓存清掉、问答笔记缓存强制重载。"""
    GRAPH_CACHE["data"] = None
    ASK_NOTES["root"] = None
    QA_CACHE.clear()


def semantic_links(text, root, exclude_title, k=2):
    try:
        import relations as RL
        import qa as QA
        lib = [n for n in QA.load_lib(root) if n["title"] != exclude_title]
        if not lib:
            return []
        docs = [n["title"] + " " + n["body"][:800] for n in lib] + [text]
        vecs = RL.tfidf(docs)
        qv = vecs[-1]
        scored = sorted(((RL.cos(v, qv), n) for v, n in zip(vecs[:-1], lib)),
                        key=lambda x: -x[0])
        return [n["title"] for s, n in scored[:k] if s > 0.05]
    except Exception:
        return []


def render_record(d, date):
    """把一次问答存成 md。原话照搬 + 元信息，判断和证据都不改写。"""
    L = []
    L.append("---")
    L.append("date: %s" % date)
    L.append("time: %s" % time.strftime("%H:%M"))
    L.append("source: 星图 · 问笔记")
    sc = d.get("scope") or ""
    if sc:
        L.append("scope: %s" % sc)
    L.append("question: %s" % str(d.get("q") or "").replace("\n", " "))
    L.append("---")
    L.append("")
    follow = d.get("hist") or []
    for h in follow[-3:]:
        L.append("> 追问前 · 问：%s" % str(h.get("q") or ""))
        for t in (h.get("ts") or [])[:5]:
            L.append("> - %s" % t)
        L.append(">")
    L.append("")
    for i, it in enumerate(d.get("items") or [], 1):
        t = str(it.get("t") or "").strip()
        w = str(it.get("w") or "").strip()
        if not t:
            continue
        L.append("## %s" % t)
        L.append("")
        if w:
            L.append(w)
            L.append("")
        for ev in (it.get("evidence") or [])[:2]:
            qq = str(ev.get("q") or "").strip()
            src = str(ev.get("src") or "").strip()
            dt = str(ev.get("date") or "").strip()
            if not qq:
                continue
            L.append("> %s" % qq)
            tail = "—— 《%s》" % src
            if dt:
                tail += "（%s）" % dt
            L.append(tail)
            L.append("")
    return "\n".join(L).rstrip() + "\n"


class Handler(http.server.BaseHTTPRequestHandler):
    root = "."

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/save":
            try:
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n).decode("utf-8", "replace")
                d = json.loads(body)
                title = re.sub(r'[\\\\/:*?"<>|\r\n\t]+', " ",
                               str(d.get("title") or "")).strip()[:60]
                if not title:
                    title = auto_title(d)
                app_dir = os.path.dirname(os.path.abspath(__file__))
                rec_dir = os.path.join(app_dir, "记录")
                os.makedirs(rec_dir, exist_ok=True)
                date = time.strftime("%Y-%m-%d")
                base = "%s %s" % (date, title)
                fn, i = base, 1
                while os.path.exists(os.path.join(rec_dir, fn + ".md")):
                    i += 1
                    fn = "%s-%d" % (base, i)
                md = render_record(d, date)
                with open(os.path.join(rec_dir, fn + ".md"), "w",
                          encoding="utf-8", newline="\n") as f:
                    f.write(md)
                self._send(200, json.dumps({
                    "ok": True, "file": fn + ".md",
                    "path": os.path.join(rec_dir, fn + ".md")},
                    ensure_ascii=False))
            except Exception as e:
                self._send(500, json.dumps({"ok": False, "error": str(e)},
                                           ensure_ascii=False))
            return

        if parsed.path == "/api/save_note":
            try:
                n = int(self.headers.get("Content-Length") or 0)
                d = json.loads(self.rfile.read(n).decode("utf-8", "replace"))
                title = re.sub(r'[\\\\/:*?"<>|\r\n\t]+', " ",
                               str(d.get("title") or "")).strip()[:60]
                if not title:
                    title = auto_title(d)
                kb_dir = os.path.join(os.path.abspath(self.root), "星图生成")
                os.makedirs(kb_dir, exist_ok=True)
                fp = os.path.join(kb_dir, title + ".md")
                i = 1
                while os.path.exists(fp):
                    i += 1
                    fp = os.path.join(kb_dir, "%s-%d.md" % (title, i))
                # 两种内容：问答记录（render_record）或自由写作（text）
                if d.get("items") is not None:
                    body = render_record(d, time.strftime("%Y-%m-%d"))
                else:
                    text = str(d.get("text") or "").strip()
                    linked = []
                    if d.get("link"):
                        import qa as QA
                        lib = QA.load_lib(os.path.abspath(self.root))
                        ids = {x["id"]: x["title"] for x in lib}
                        for nid, t in sorted(ids.items(), key=lambda x: -len(x[1])):
                            if t == title or len(t) < 2:
                                continue
                            if t in text and ("[[" + t + "]]") not in text:
                                text = text.replace(t, "[[" + t + "]]", 1)
                                linked.append(t)
                        extra = [t for t in semantic_links(text, os.path.abspath(self.root), title)
                                 if t not in linked]
                        if extra:
                            text += "\n\n关联：" + "、".join("[[%s]]" % t for t in extra[:2])
                    body = "---\ndate: %s\nsource: 星图\n---\n\n# %s\n\n%s\n" % (
                        time.strftime("%Y-%m-%d"), title, text)
                with open(fp, "w", encoding="utf-8", newline="\n") as f:
                    f.write(body)
                # 新笔记直接挂到「星图生成」组（有分类缓存时），星空立即长出来
                cl = clusters_of(os.path.abspath(self.root))
                if cl is not None:
                    cl.setdefault("by_id", {})[os.path.splitext(os.path.basename(fp))[0]] = "星图生成"
                    try:
                        cfp = os.path.join(CACHE_DIR, "clusters-%s.json"
                                           % os.path.basename(os.path.normpath(self.root)))
                        with open(cfp, "w", encoding="utf-8", newline="\n") as f:
                            json.dump(cl, f, ensure_ascii=False)
                    except Exception:
                        pass
                invalidate_caches()
                self._send(200, json.dumps({"ok": True,
                    "file": os.path.basename(fp),
                    "group": "星图生成",
                    "path": fp}, ensure_ascii=False))
            except Exception as e:
                self._send(500, json.dumps({"ok": False, "error": str(e)},
                                           ensure_ascii=False))
            return

        if parsed.path == "/api/chains":
            try:
                n = int(self.headers.get("Content-Length") or 0)
                d = json.loads(self.rfile.read(n).decode("utf-8", "replace"))
                name = re.sub(r'[\\\\/:*?"<>|\r\n\t]+', " ",
                              str(d.get("name") or "")).strip()[:30] or "未命名链路"
                steps = [str(x).strip() for x in (d.get("steps") or []) if str(x).strip()]
                if not steps:
                    raise ValueError("链路至少要有 1 个问题")
                save_chain(name, steps)
                self._send(200, json.dumps({"ok": True, "name": name, "n": len(steps)},
                                           ensure_ascii=False))
            except Exception as e:
                self._send(500, json.dumps({"ok": False, "error": str(e)},
                                           ensure_ascii=False))
            return

        self._send(404, json.dumps({"error": "no such endpoint"},
                                   ensure_ascii=False))

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = urllib.parse.unquote(parsed.path)
        query = urllib.parse.parse_qs(parsed.query)

        if path == "/api/version":
            # 给"新窗口找旧窗口"用：应答里带 app 标记，说明这个端口上跑的是星图自己
            self._send(200, json.dumps({
                "app": APP_ID, "pid": os.getpid(),
                "root": self.root, "build": BUILD,
                "lib": lib_name(self.root),
            }, ensure_ascii=False))
            return

        if path == "/api/graph":
            self._send(200, json.dumps(get_graph(self.root), ensure_ascii=False))
            return

        if path == "/api/cluster":
            force = (query.get("force") or ["0"])[0] == "1"
            try:
                import cluster as cl
                d = cl.build(self.root, force=force)
                GRAPH_CACHE["key"] = None          # 分类变了，星图要重算
                self._send(200, json.dumps({
                    "ok": True,
                    "cached": d.get("cached", False),
                    "model": d.get("model", ""),
                    "clusters": [{"name": c["name"], "n": c["n"]} for c in d["clusters"]],
                }, ensure_ascii=False))
            except Exception as e:
                self._send(500, json.dumps({"error": str(e)}, ensure_ascii=False))
            return

        if path == "/api/analyze":
            kind = (query.get("kind") or ["talent"])[0]
            if kind not in ("talent", "canvas", "next"):
                self._send(400, json.dumps({"error": "unknown kind"}))
                return
            force = (query.get("force") or ["0"])[0] == "1"
            try:
                self._send(200, json.dumps(analyze_cached(self.root, kind, force),
                                           ensure_ascii=False))
            except Exception as e:
                self._send(500, json.dumps({"error": str(e)}, ensure_ascii=False))
            return

        if path == "/api/profile":
            # 个人图谱：有档案就给，没有才现算（只花一次钱）
            force = (query.get("force") or ["0"])[0] == "1"
            try:
                import profile as pf
                self._send(200, json.dumps(pf.build_data(self.root, force=force),
                                           ensure_ascii=False))
            except Exception as e:
                self._send(500, json.dumps({"error": str(e)}, ensure_ascii=False))
            return

        if path == "/api/seeds":
            # 入口问题不写死：按"你现在站在哪"生成，且每个问题背后的动作不同。
            # 全是"找毛病"那一类的话，问四个也像问一个。
            g = (query.get("g") or [""])[0].strip()
            gd = get_graph(self.root)
            seeds = []
            ctx = {"kind": "global", "name": "", "n": gd.get("total", 0)}
            if g:
                ids = [n["id"] for n in gd["nodes"] if n["group"] == g]
                ctx = {"kind": "group", "name": g, "n": len(ids)}
                for op, q in [
                    ("梳理", "关于「%s」，我现在已经形成了哪些判断？这些判断分别到了什么程度？" % g),
                    ("演变", "我在「%s」上的理解，最早和最近有什么不同？" % g),
                    ("盘点", "「%s」里哪些内容已经完整，哪些还只有一个开头？" % g),
                    ("反例", "「%s」里有没有不符合主流解释、但能推翻或补充它的笔记？" % g),
                    ("迁移", "「%s」里已经想通的办法，能否解释或补足另一个主题里的现象？" % g),
                    ("待验证", "「%s」里哪些判断有笔记支持，但还缺现实结果的验证？" % g),
                ]:
                    seeds.append({"op": op, "q": q})
            elif gd.get("total", 0) == 0:
                # 一篇都没有：这里没东西可问，就不端问题出来。
                # 「现在的心情如何」那类轻问题属于记录面板（前端 GUIDE_LOCAL），不在这里。
                pass
            else:
                gs = [x for x in gd["groups"] if x and x != "未分类"]
                top = gs[0] if gs else ""
                second = gs[1] if len(gs) > 1 else top
                seeds.append({"op": "主线", "q": "这些笔记里，我反复回到的主题是什么？它们之间是什么关系？"})
                if top:
                    seeds.append({"op": "盘点", "q": "「%s」这个主题里，哪些想法已经成形，哪些还只是开头？" % top})
                if second and second != top:
                    seeds.append({"op": "迁移", "q": "「%s」里的方法或机制，能不能解释「%s」里的现象？请用两篇原文对照。" % (top, second)})
                by_id = {n["id"]: n for n in gd["nodes"]}
                cross = []
                for e in gd["edges"]:
                    a, b = by_id.get(e["source"]), by_id.get(e["target"])
                    if a and b and a["group"] != b["group"]:
                        cross.append((e.get("w") or 0.9, a, b))
                if cross:
                    _, a, b = sorted(cross, key=lambda x: -x[0])[0]
                    seeds.append({"op": "连接", "q": "《%s》和《%s》在说同一件事吗？它们的共同机制和差别分别是什么？" % (a["title"], b["title"])})
                seeds.extend([
                    {"op": "演变", "q": "我最早的想法和最近的想法相比，哪些结论被保留、改写或推翻了？"},
                    {"op": "反证", "q": "有没有哪篇笔记不符合我反复出现的自我描述？它提供了什么反证？"},
                ])
            self._send(200, json.dumps({"context": ctx, "seeds": seeds[:6]},
                                       ensure_ascii=False))
            return

        if path == "/api/seeds/gen":
            # 现场按这个库生成问题：只在使用者按「生成」时才花钱。
            # 库指纹没变 → 直接给上次那份（cached=1）；变了才重问模型。
            try:
                gd = get_graph(self.root)
                d = seeds_generate(self.root, gd,
                                   (query.get("force") or ["0"])[0] == "1")
                seen = {}
                for it in hist_list(self.root):
                    k = norm_q(it["q"])
                    if k and k not in seen:
                        seen[k] = it
                for sd in (d.get("seeds") or []):
                    h = seen.get(norm_q(sd["q"]))
                    sd["asked"] = ({"id": h["id"], "at": h["at"],
                                    "n_cited": h["n_cited"]} if h else None)
                self._send(200, json.dumps(d, ensure_ascii=False))
            except Exception as e:
                self._send(500, json.dumps({"error": str(e)}, ensure_ascii=False))
            return

        if path == "/api/qbank":
            # 问题库：九类固定问句 + 每条问过没有（问过的在界面上点亮，一眼认出来）
            try:
                qb = load_qbank()
                seen = {}
                for it in hist_list(self.root):
                    k = norm_q(it["q"])
                    if k and k not in seen:
                        seen[k] = it
                cats = []
                for c in (qb.get("cats") or []):
                    qs = []
                    for q in (c.get("q") or []):
                        h = seen.get(norm_q(q))
                        qs.append({"q": q, "asked": (
                            {"id": h["id"], "at": h["at"], "n_cited": h["n_cited"]}
                            if h else None)})
                    cats.append({"key": c.get("key", ""), "name": c.get("name", ""),
                                 "intro": c.get("intro", ""), "q": qs})
                self._send(200, json.dumps({"cats": cats, "n_asked": len(seen)},
                                           ensure_ascii=False))
            except Exception as e:
                self._send(500, json.dumps({"error": str(e)}, ensure_ascii=False))
            return

        if path == "/api/history":
            # 回看入口：列表只给摘要；带 id 才读整份，复原那一次的星和答案
            try:
                hid = (query.get("id") or [""])[0].strip()
                now_n = get_graph(self.root).get("total", 0)
                if hid:
                    rec = hist_load(self.root, hid)
                    rec["now_notes"] = now_n
                    rec["stale"] = (now_n != rec.get("n_notes"))
                    rec["from_history"] = hid
                    self._send(200, json.dumps(rec, ensure_ascii=False))
                else:
                    try:
                        lim = int((query.get("limit") or ["300"])[0])
                    except Exception:
                        lim = 300
                    self._send(200, json.dumps({
                        "items": hist_list(self.root, lim),
                        "now_notes": now_n}, ensure_ascii=False))
            except Exception as e:
                self._send(500, json.dumps({"error": str(e)}, ensure_ascii=False))
            return

        if path == "/api/neighbors":
            # 单篇笔记的"相邻"：真双链 + 语义相近，用来把散篇串起来
            nid = (query.get("id") or [""])[0]
            gd = get_graph(self.root)
            title_of = {n["id"]: n["title"] for n in gd["nodes"]}
            group_of = {n["id"]: n["group"] for n in gd["nodes"]}
            rel = {}
            for e in gd["edges"]:
                if e["source"] == nid:
                    other, w = e["target"], e.get("w") or 0.9
                elif e["target"] == nid:
                    other, w = e["source"], e.get("w") or 0.9
                else:
                    continue
                if other not in title_of:
                    continue
                if other not in rel or w > rel[other]["w"]:
                    rel[other] = {"id": other, "title": title_of[other],
                                  "group": group_of.get(other, ""),
                                  "w": round(float(w), 3),
                                  "type": e["type"]}
            out = sorted(rel.values(), key=lambda x: -x["w"])[:5]
            self._send(200, json.dumps({"id": nid, "neighbors": out},
                                       ensure_ascii=False))
            return

        if path == "/api/ask":
            # 问一句，去库里检索 + 生成，带真实原话和出处
            q = (query.get("q") or [""])[0].strip()
            if not q:
                self._send(400, json.dumps({"error": "no question"}, ensure_ascii=False))
                return
            g = (query.get("g") or [""])[0].strip()
            anchor = (query.get("n") or [""])[0].strip()
            h = (query.get("h") or [""])[0].strip()
            hist = []
            if h:
                try:
                    hist = json.loads(h)
                except Exception:
                    hist = []
            key = "%s|%s|%s|%s" % (g, anchor, q,
                    hashlib.md5(h.encode("utf-8")).hexdigest()[:10] if h else "")
            # 问过就认：同问句同范围 → 直接给回那一次（连同当时亮起的星）。
            # 追问（带 h）不认历史：它挂在上一轮上，换上下文就不是同一个问题。
            fresh = (query.get("fresh") or [""])[0] == "1"
            if not h:
                try:
                    hit = hist_find(self.root, q, g, anchor, fresh)
                except Exception:
                    hit = None
                if hit:
                    try:
                        rec = hist_load(self.root, hit["id"])
                        now_n = get_graph(self.root).get("total", 0)
                        rec["from_history"] = hit["id"]
                        rec["now_notes"] = now_n
                        rec["stale"] = (now_n != rec.get("n_notes"))
                        self._send(200, json.dumps(rec, ensure_ascii=False))
                        return
                    except Exception:
                        pass
            if QA_CACHE.get(key):
                self._send(200, json.dumps(QA_CACHE[key], ensure_ascii=False))
                return
            try:
                import qa as QA
                if ASK_NOTES["root"] != self.root:
                    ASK_NOTES["notes"] = QA.load_lib(self.root)
                    ASK_NOTES["root"] = self.root
                scope = None
                if g or anchor:
                    gd = get_graph(self.root)
                    scope = set()
                    if g:
                        scope = {n["id"] for n in gd["nodes"] if n["group"] == g}
                    if anchor:
                        scope.add(anchor)
                        for e in gd["edges"]:
                            if e["source"] == anchor:
                                scope.add(e["target"])
                            elif e["target"] == anchor:
                                scope.add(e["source"])
                res = QA.ask(ASK_NOTES["notes"], q, scope=scope, hist=hist)
                res["scope"] = g
                res["note"] = anchor
                # 正文不下发，只留能点开的身份
                res["picked"] = [{"id": n["id"], "title": n["title"], "dir": n["dir"]}
                                 for n in (res.get("picked") or [])]
                if res.get("answer"):
                    QA_CACHE[key] = res
                    # 自动留一份问答历史：问题 + 答案原文 + 当时亮了哪些星 + 当时库里几篇。
                    # 有了这几样，下一次点开历史就能把这片星空复原成那一刻。
                    try:
                        gd = get_graph(self.root)
                        cited = []
                        for a in res["answer"]:
                            if a.get("id"):
                                cited.append(a["id"])
                            for ev in (a.get("evidence") or []):
                                if ev.get("id"):
                                    cited.append(ev["id"])
                        chain = {}
                        cj = (query.get("chain") or [""])[0].strip()
                        if cj:
                            try:
                                chain = json.loads(cj)
                            except Exception:
                                chain = {}
                        hist_save(self.root, {
                            "q": q, "g": g, "n": anchor,
                            "n_notes": gd.get("total", 0),
                            "cited": sorted(set(cited)),
                            "answer": res["answer"],
                            "picked": res.get("picked") or [],
                            "dropped": res.get("dropped", 0),
                            "dt": res.get("dt", 0),
                            "chain": chain,
                        })
                    except Exception:
                        pass
                self._send(200, json.dumps(res, ensure_ascii=False))
            except Exception as e:
                self._send(500, json.dumps({"error": str(e)}, ensure_ascii=False))
            return

        if path == "/api/open_folder":
            try:
                os.startfile(os.path.abspath(self.root))
                self._send(200, json.dumps({"ok": True}, ensure_ascii=False))
            except Exception as e:
                self._send(500, json.dumps({"ok": False, "error": str(e)},
                                           ensure_ascii=False))
            return

        if path == "/api/chains":
            self._send(200, json.dumps(load_chains(), ensure_ascii=False))
            return

        if path == "/api/note":
            nid = (query.get("id") or [""])[0]
            if NOTES_CACHE["root"] != self.root:
                NOTES_CACHE["by_id"] = load_notes(self.root)
                NOTES_CACHE["root"] = self.root
            note = NOTES_CACHE["by_id"].get(nid)
            if not note:
                self._send(404, json.dumps({"error": "not found"}, ensure_ascii=False))
                return
            # 正文按需读：图数据不带正文（247 篇会很大），点开哪篇读哪篇。
            # 之前 parse_note 把 body 算出来却没返回，所以点星只看到标题，正文是空的。
            out = dict(note)
            try:
                with open(note["path"], encoding="utf-8", errors="replace") as f:
                    raw = f.read()
                m = RE_FM.match(raw)
                out["body"] = (raw[m.end():] if m else raw).strip()
            except Exception as e:
                out["body"] = ""
                out["error"] = str(e)
            out.pop("path", None)
            self._send(200, json.dumps(out, ensure_ascii=False))
            return

        if path == "/" or path == "":
            path = "/index.html"

        fp = os.path.normpath(os.path.join(WEB, path.lstrip("/")))
        if not fp.startswith(WEB) or not os.path.isfile(fp):
            self._send(404, "not found", "text/plain; charset=utf-8")
            return

        ctype = "text/html; charset=utf-8"
        if fp.endswith(".js"):
            ctype = "application/javascript; charset=utf-8"
        elif fp.endswith(".css"):
            ctype = "text/css; charset=utf-8"
        with open(fp, "rb") as f:
            self._send(200, f.read(), ctype)


def _is_python(pid):
    """确认这个 pid 真的是 python 进程，避免 pid 被系统复用后误杀别的程序。"""
    try:
        import ctypes
        h = ctypes.windll.kernel32.OpenProcess(0x1000, False, int(pid))  # QUERY_LIMITED_INFORMATION
        if not h:
            return False
        try:
            buf = ctypes.create_unicode_buffer(1024)
            size = ctypes.c_uint(1024)
            if not ctypes.windll.kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                return False
            return "python" in buf.value.lower()
        finally:
            ctypes.windll.kernel32.CloseHandle(h)
    except Exception:
        return False


def _old_instances(ports):
    """找出端口上跑着的旧星图服务（应答 /api/version 且 app 标记对上）"""
    import urllib.request
    found = []
    for p in ports:
        try:
            with urllib.request.urlopen("http://127.0.0.1:%d/api/version" % p, timeout=0.35) as r:
                d = json.loads(r.read().decode("utf-8"))
        except Exception:
            continue
        pid = d.get("pid")
        if d.get("app") == APP_ID and isinstance(pid, int) and pid != os.getpid():
            found.append((p, pid, d.get("root", "")))
    return found


def _listener_pids(ports):
    """不用第三方库，从 netstat 里找出占着这些端口的 pid（覆盖回答不了 /api/version 的老版本）"""
    out = []
    try:
        import subprocess
        r = subprocess.run(["netstat", "-ano", "-p", "TCP"], capture_output=True,
                           timeout=6)
        text = r.stdout.decode("gbk", "replace") + r.stdout.decode("utf-8", "replace")
    except Exception:
        return out
    for line in text.splitlines():
        if "LISTENING" not in line.upper():
            continue
        parts = line.split()
        if len(parts) < 5:
            continue
        local = parts[1]
        if ":" not in local:
            continue
        try:
            p = int(local.rsplit(":", 1)[1])
            pid = int(parts[-1])
        except ValueError:
            continue
        if p in ports and pid and pid != os.getpid():
            out.append((p, pid))
    return out


def _takeover(ports, root=None):
    """启动前先清场：同一个端口只留一个星图窗口，不然浏览器看到的是旧那份数据。
    root 给了就只接管"同一个笔记库"的旧实例；别的库（--multi 试验库）并存不杀。"""
    killed = _old_instances(ports)
    if root is not None:
        # 旧实例应答里没有 root 字段时视为"不知道"，按老规矩接管
        killed = [k for k in killed if not k[2] or k[2] == root]

    # 老版本不会应答 /api/version，靠 netstat 找占用者；确认是 python 才动手
    for p, pid in _listener_pids(set(ports)):
        if any(pid == k[1] for k in killed):
            continue
        if os.name == "nt" and not _is_python(pid):
            continue
        killed.append((p, pid, ""))

    # pid 文件兜底：只杀"同库"的残留（试验库 --multi 不写此文件，天然免疫）
    pf = os.path.join(CACHE_DIR, "serve.pid")
    try:
        with open(pf, encoding="utf-8") as f:
            d = json.loads(f.read() or "{}")
        old = int(d.get("pid") or 0)
        old_root = d.get("root") or ""
    except Exception:
        old, old_root = 0, ""
    if (old and old != os.getpid() and all(old != k[1] for k in killed)
            and (root is None or not old_root or old_root == root)):
        if os.name == "nt" and not _is_python(old):
            old = 0
        if old:
            killed.append((None, old, old_root))

    for _p, pid, _r in killed:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    if killed:
        for _ in range(20):                     # 最多等 2 秒让旧进程退干净
            time.sleep(0.1)
            if not any(_is_python(k[1]) for k in killed):
                break
    if killed:
        print("已关掉上次没退出的星图窗口 %d 个（%s）"
              % (len(killed), "、".join("PID %d" % k[1] for k in killed)))
    return killed


def main():
    sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)

    # 默认读 demo-notes；如果之前用「选择笔记文件夹.bat」选过，就读那个
    default_root = os.path.join(HERE, "demo-notes")
    conf = os.path.join(HERE, "config.json")
    if os.path.isfile(conf):
        try:
            with open(conf, encoding="utf-8") as f:
                r = json.load(f).get("root")
            if r and os.path.isdir(r):
                default_root = r
        except Exception:
            pass

    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=default_root)
    ap.add_argument("--port", type=int, default=8777)
    ap.add_argument("--open", action="store_true", help="服务起来后自动打开浏览器")
    ap.add_argument("--multi", action="store_true",
                    help="多实例模式：不清场、不接管其他实例，用于并行跑第二个库（试验库）")
    args = ap.parse_args()

    root = os.path.abspath(args.root)
    if not os.path.isdir(root):
        print("目录不存在: %s" % root)
        sys.exit(1)

    Handler.root = root

    # 端口被占（上一次窗口没关干净）就往后退，不崩掉闪退。
    # 注意：Windows 上 allow_reuse_address 会让两个进程都 bind 成功、抢同一个端口，
    # 光靠 bind 抛异常检测不出来，所以先连一下探探有没有人在听。
    def busy(p):
        s = socket.socket()
        s.settimeout(0.2)
        try:
            s.connect(("127.0.0.1", p))
            return True
        except OSError:
            return False
        finally:
            s.close()

    httpd = None
    port = args.port
    span = list(range(args.port, args.port + 12))

    # 先清场：上次的窗口没关，就把它收掉，否则两个窗口抢一个端口，
    # 浏览器刷新时随机拿到旧数据——这就是"改了没反应"的真凶。
    # --multi 时不清场：并行跑第二个库（试验库），各实例互不干扰。
    if args.multi:
        print("多实例模式：不清场，与其他实例并存")
    else:
        _takeover(span, root)
    for cand in span:
        if busy(cand):
            print("端口 %d 已被别的程序占用，换下一个" % cand)
            continue
        try:
            httpd = http.server.ThreadingHTTPServer(("127.0.0.1", cand), Handler)
            port = cand
            break
        except OSError:
            httpd = None
            continue
    if httpd is None:
        print("端口 %d~%d 都被占用，起动不了。" % (args.port, args.port + 11))
        sys.exit(2)

    url = "http://127.0.0.1:%d" % port
    if not args.multi:
        # 试验库不写 pid 文件：主库重启时靠它识别"同库旧实例"，试验库天然不被误杀
        try:
            os.makedirs(CACHE_DIR, exist_ok=True)
            with open(os.path.join(CACHE_DIR, "serve.pid"), "w", encoding="utf-8") as f:
                json.dump({"pid": os.getpid(), "root": root}, f)
        except Exception:
            pass

    print("笔记目录: %s" % root)
    print("版本: %s" % BUILD)
    print("打开浏览器访问: %s" % url)
    print("按 Ctrl+C 停止")
    print()

    if args.open:
        threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()

    with httpd:
        httpd.serve_forever()


if __name__ == "__main__":
    main()
