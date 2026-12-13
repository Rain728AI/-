"""
让模型读一遍笔记清单，按「内容主题」分组成星座。

只产出分类结果（谁和谁一组、组叫什么），**不动任何文件夹、不改任何笔记**。

用法：
    python cluster.py                     读 config.json 里的库
    python cluster.py --root "D:/笔记"
    python cluster.py --force             忽略缓存重新分

结果缓存在 _cache/clusters-<目录名>.json，同一个库不重复花钱。
"""

import argparse
import json
import os
import re
import sys

import analyze as az
import relations
import serve

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE_DIR = os.path.join(HERE, "_cache")

# 给模型的清单：标题信息量最大，摘要只留开头一小段
BRIEF_CHARS = 80

RE_FENCE = re.compile(r"```.*?```", re.S)
RE_FM = re.compile(r"^---\s*\n.*?\n---\s*\n", re.S)
RE_MD = re.compile(r"[#*>`\-\[\]\(\)]+")
RE_WS = re.compile(r"\s+")


def brief(text, n=BRIEF_CHARS):
    t = RE_FENCE.sub(" ", text)
    t = RE_FM.sub(" ", t)
    t = RE_MD.sub(" ", t)
    t = RE_WS.sub("", t)
    return t[:n]


def collect(root):
    """按 serve.py 同一套规则读笔记，保证 id 和星图里的一致。"""
    notes = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames
                       if d not in serve.SKIP_DIRS and not d.startswith(".")
                       and not d.startswith("_")]
        for fn in filenames:
            if not fn.lower().endswith(".md"):
                continue
            path = os.path.join(dirpath, fn)
            try:
                n = serve.parse_note(path, dirpath)
                with open(path, encoding="utf-8", errors="replace") as f:
                    raw = f.read()
            except Exception:
                continue
            n["brief"] = brief(raw)
            n["link_n"] = len(n["links"])
            notes.append(n)
    notes.sort(key=lambda x: x["id"])
    return notes


def make_list(notes):
    out = []
    for i, n in enumerate(notes, 1):
        out.append("%d|%s|%s" % (i, n["title"], n["brief"]))
    return "\n".join(out)


SYS = """你在给一个人的个人笔记库做主题分组。

输入是每篇笔记的「编号 | 标题 | 正文开头」。你要按**内容在讲什么**分组，不是按文件名、不是按文件夹。

规则：
1. 分成 8-14 组，每组至少 5 篇，最多不超过 60 篇。
2. 每篇必须且只能进一组，编号不能漏、不能重复。
3. 组名 4-8 个字，直白的名词短语，说清这组在讲什么。不要比喻、不要拟人、不要用"座/星球/宇宙"这种装饰词。
   好例子：「MBTI 类型观察」「依恋与关系」「自我审视」「能量与作息」「学习方法」「情绪机制」
   坏例子：「灵魂栖息地」「思维星云」「内在宇宙」「其他」「杂项」
4. 组与组之间要互斥。同一件事的不同侧面放一组，不要拆成两组。
5. 笔记之间如果互相引用，通常该在同一组；但如果标题内容明显不同，以内容为准。

只输出 JSON，不要任何解释、不要代码块标记：
{"clusters":[{"name":"组名","ids":[1,2,3]}]}"""


def _all_objects(t):
    """模型有时会输出好几段 JSON（或者 JSON 后面又补一段），全部捞出来。"""
    dec = json.JSONDecoder()
    out, i = [], 0
    while i < len(t):
        k = t.find("{", i)
        if k < 0:
            break
        try:
            obj, end = dec.raw_decode(t, k)
            out.append(obj)
            i = end
        except ValueError:
            i = k + 1
    return out


def parse_out(text, n):
    """容错解析：去掉代码块标记，捞出所有 JSON 对象，取带 clusters 的合并。"""
    t = text.strip()
    t = re.sub(r"^```(?:json)?\s*", "", t)
    t = re.sub(r"\s*```$", "", t)

    clusters = []
    for obj in _all_objects(t):
        cs = obj.get("clusters") if isinstance(obj, dict) else None
        if isinstance(cs, list):
            clusters.extend(cs)
    if not clusters:
        raise ValueError("模型没返回 clusters：\n" + text[:800])

    seen = {}
    clean = []
    for c in clusters:
        if not isinstance(c, dict):
            continue
        name = str(c.get("name", "")).strip()[:12]
        ids = []
        for raw in c.get("ids", []):
            try:
                k = int(raw)
            except (TypeError, ValueError):
                continue
            if 1 <= k <= n and k not in seen:
                seen[k] = name
                ids.append(k)
        if name and ids:
            clean.append({"name": name, "ids": ids})

    missing = [k for k in range(1, n + 1) if k not in seen]
    return clean, missing


def fill_missing(clean, missing, notes):
    """模型漏掉的编号，按双链关系塞进最常链接的那一组；都没关系就单独成组。"""
    idx_of = {}
    for c in clean:
        for k in c["ids"]:
            idx_of[k] = c["name"]

    orphan = []
    for k in missing:
        note = notes[k - 1]
        target = {}
        for lk in note["links"]:
            for kk, cname in idx_of.items():
                if notes[kk - 1]["title"].lower() == lk.lower() or notes[kk - 1]["id"].lower() == lk.lower():
                    target[cname] = target.get(cname, 0) + 1
        if target:
            best = max(target.items(), key=lambda x: x[1])[0]
            for c in clean:
                if c["name"] == best:
                    c["ids"].append(k)
                    idx_of[k] = best
                    break
        else:
            orphan.append(k)

    if orphan:
        clean.append({"name": "未归类", "ids": orphan})
    return clean


def merge_small(clean, notes, min_members=5):
    """少于 min_members 篇的组，把成员按内容相似度并回最像的大组。
    2 篇的星座在星图上是孤零零一个点，不如并进去。"""
    if len(clean) < 2:
        return clean
    texts = [(n["title"] or "") + " " + (n.get("brief") or "") for n in notes]
    vecs = relations.tfidf(texts)

    # 反复几轮：并完之后大组只会更大，通常一轮就够
    for _ in range(4):
        small = [c for c in clean if len(c["ids"]) < min_members]
        big = [c for c in clean if len(c["ids"]) >= min_members]
        if not small or not big:
            break
        for c in small:
            for k in c["ids"]:
                # big 里存的是 1-based 编号，relations 用的是 0-based 下标
                big0 = [{"name": b["name"], "ids": [x - 1 for x in b["ids"]]} for b in big]
                name, _s = relations.nearest_group(vecs, k - 1, big0, None)
                for b in big:
                    if b["name"] == name:
                        b["ids"].append(k)
                        break
            clean = [x for x in clean if x is not c]
    return [c for c in clean if c["ids"]]


def finalize(clean, notes, model="", cached=False):
    """把 clean（1-based 编号）落成最终结构。小簇合并在这里统一做。"""
    clean = merge_small(clean, notes)

    clusters, by_idx = [], {}
    for c in clean:
        members = []
        for k in c["ids"]:
            n = notes[k - 1]
            members.append(n["id"])
            by_idx[n["id"]] = c["name"]
        clusters.append({"name": c["name"], "members": members, "n": len(members)})

    clusters.sort(key=lambda x: -x["n"])
    return {
        "count": len(notes),
        "model": model,
        "clusters": clusters,
        "by_id": by_idx,
        "cached": cached,
    }


def _to_clean(data, notes):
    idx_of = {n["id"]: i for i, n in enumerate(notes)}
    clean = []
    for c in data.get("clusters", []):
        ids = [idx_of[m] + 1 for m in c.get("members", []) if m in idx_of]
        if ids:
            clean.append({"name": c["name"], "ids": ids})
    return clean


def build(root, model="gpt-6.2-sol", force=False):
    notes = collect(root)
    if not notes:
        raise ValueError("这个目录里没有 .md 笔记")

    os.makedirs(CACHE_DIR, exist_ok=True)
    base = os.path.basename(os.path.normpath(root))
    fp = os.path.join(CACHE_DIR, "clusters-%s.json" % base)
    if not force and os.path.isfile(fp):
        data = None
        try:
            with open(fp, encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            data = None
        if data and data.get("count") == len(notes):
            # 旧缓存可能还有小簇，这里补一次合并（纯本地，不花钱）。
            # finalize 放在 try 外面：它出错要直接抛出来，绝不能静默掉头再去调一次 API。
            out = finalize(_to_clean(data, notes), notes,
                           data.get("model", ""), cached=True)
            with open(fp, "w", encoding="utf-8") as f:
                json.dump(out, f, ensure_ascii=False, indent=1)
            return out

    lst = make_list(notes)
    print("清单 %d 篇 / %d 字，发给模型…" % (len(notes), len(lst)))
    text = az.call_api(
        [{"role": "system", "content": SYS},
         {"role": "user", "content": "共 %d 篇：\n%s" % (len(notes), lst)}],
        model=model, max_tokens=6000, timeout=300)

    # 原始返回落盘，格式出问题时能直接看模型到底写了什么
    with open(os.path.join(CACHE_DIR, "last-cluster-raw.txt"), "w", encoding="utf-8") as f:
        f.write(text)

    clean, missing = parse_out(text, len(notes))
    if missing:
        print("模型漏了 %d 篇，按双链补进去" % len(missing))
        clean = fill_missing(clean, missing, notes)

    data = finalize(clean, notes, model, cached=False)
    with open(fp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    return data


def main():
    sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
    default_root = None
    conf = os.path.join(HERE, "config.json")
    if os.path.isfile(conf):
        try:
            with open(conf, encoding="utf-8") as f:
                default_root = json.load(f).get("root")
        except Exception:
            pass

    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=default_root or os.path.join(HERE, "demo-notes"))
    ap.add_argument("--model", default="gpt-6.2-sol")
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()

    root = os.path.abspath(args.root)
    d = build(root, args.model, args.force)
    print("分成了 %d 组：" % len(d["clusters"]))
    for c in d["clusters"]:
        print("  %-16s %3d 篇" % (c["name"], c["n"]))


if __name__ == "__main__":
    main()
