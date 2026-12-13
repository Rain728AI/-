# -*- coding: utf-8 -*-
"""
个人图谱：把 enrich 的逐篇档案 + 主题聚类，汇总成「主题当骨架、特质挂上去」的一张图。

三层：
  1. 骨架  12 个主题 —— 每个主题带硬统计（色彩分布 / 想 vs 做 / 落地率 / 停了多久 / 驱动与阻碍 / 代表原话）
  2. 连接  主题之间只连两种真实关系：内容相近（TF-IDF 余弦）与真有双链（不是猜的）
  3. 特质  一次模型调用，从全库归纳 8~14 条「反复出现的模式」，每条必须挂在具体主题上、
           必须引用真实笔记编号。校验不过的整条删。

输出 _cache/profile-<库名>.json，前端直接读。

用法：
    python profile.py
    python profile.py --root "D:/笔记" --force
"""

import argparse
import collections
import json
import os
import re
import sys

import analyze
import enrich
import relations

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(HERE, "_cache")

V = 1

KINDS = {
    "engine": "引擎：什么让它动起来",
    "struct": "结构：怎么处理信息和做判断",
    "friction": "摩擦：什么让它停下或空转",
    "cost": "代价：这套做法的背面",
}


def load_clusters(root):
    base = os.path.basename(os.path.normpath(root))
    fp = os.path.join(CACHE, "clusters-%s.json" % base)
    if not os.path.isfile(fp):
        return None
    with open(fp, encoding="utf-8") as f:
        return json.load(f)


def norm_id(x):
    return re.sub(r"\s+", "", str(x or "")).lower()


def build_stats(root):
    """纯统计，不调模型。主题 / 色彩 / 想vs做 / 落地 / 驱动阻碍 / 代表笔记"""
    facts = analyze.collect(root)
    by_id = {f["id"]: f for f in facts}
    base = os.path.basename(os.path.normpath(root))
    fp = os.path.join(CACHE, "enrich-%s.json" % base)
    arch = {}
    if os.path.isfile(fp):
        with open(fp, encoding="utf-8") as f:
            arch = json.load(f).get("items") or {}

    cl = load_clusters(root)
    groups = []          # [(name, [ids])]
    if cl:
        for c in cl.get("clusters") or []:
            ids = [m for m in (c.get("members") or []) if m in by_id]
            if ids:
                groups.append((c.get("name") or "未命名", ids))

    # 落到聚类里没有的笔记：按标题+摘要找最像的那组（不丢星）
    covered = {i for _, ids in groups for i in ids}
    missing = [f for f in facts if f["id"] not in covered]
    if missing and groups:
        docs = []
        for f in facts:
            a = arch.get(f["id"]) or {}
            docs.append(f["title"] + " " + (a.get("c") or "") + " " + f["excerpt"])
        vecs = relations.tfidf(docs)
        idx_of = {f["id"]: k for k, f in enumerate(facts)}
        # nearest_group 要的是「组成员的向量下标」，不是笔记 id
        gv = [{"name": "g%d" % k, "ids": [idx_of[i] for i in ids if i in idx_of]}
              for k, (_, ids) in enumerate(groups)]
        for f in missing:
            name, score = relations.nearest_group(vecs, idx_of[f["id"]], gv, None)
            if name is None:
                continue
            gi = int(name[1:])
            groups[gi][1].append(f["id"])
    elif missing:
        groups = [("全部笔记", [f["id"] for f in facts])]

    today = analyze.datetime.date.today()

    themes = []
    for gi, (name, ids) in enumerate(groups):
        recs = [(i, arch.get(i) or {}) for i in ids]
        fm_of = lambda i: (arch.get(i) or {}).get("fm") or {}

        def tally(key):
            c = collections.Counter()
            for i, _ in recs:
                v = fm_of(i).get(key)
                if isinstance(v, list):
                    for x in v:
                        c[x] += 1
                elif v:
                    c[v] += 1
            return c

        col = tally("色彩")
        typ = tally("type")
        drv = collections.Counter()
        brk = collections.Counter()
        for _, a in recs:
            for d in a.get("d") or []:
                drv[d] += 1
            for b in a.get("b") or []:
                brk[b] += 1
        last = max((by_id[i]["date"] for i in ids), default="")
        try:
            idle = (today - analyze.datetime.date.fromisoformat(last)).days
        except Exception:
            idle = -1

        # 代表笔记：被引多、字数足、有校验过的原话，各挑一句
        cand = sorted(
            [(i, a) for i, a in recs if a.get("q")],
            key=lambda t: (-(by_id[t[0]]["links_in"]), -(t[1].get("words") or 0))
        )
        reps = []
        seen_c = set()
        for i, a in cand:
            key = (a.get("c") or "")[:10]
            if key in seen_c:
                continue
            seen_c.add(key)
            reps.append({"id": i, "title": a.get("title") or by_id[i]["title"],
                         "c": a.get("c") or "", "q": a.get("q") or "",
                         "date": by_id[i]["date"]})
            if len(reps) >= 3:
                break

        themes.append({
            "id": "t%d" % gi, "name": name, "n": len(ids),
            "pos": col.get("正向", 0), "neu": col.get("中性", 0) + col.get("中立", 0),
            "neg": col.get("负向", 0),
            "insight": typ.get("insight", 0), "act": typ.get("action", 0),
            "done": sum(1 for i in ids if (fm_of(i).get("status") or "") == "✅"),
            "words": sum(by_id[i]["words"] for i in ids),
            "in": sum(by_id[i]["links_in"] for i in ids),
            "last": last, "idle": idle,
            "drivers": [[k, c] for k, c in drv.most_common(5)],
            "brakes": [[k, c] for k, c in brk.most_common(5)],
            "fn": dict(collections.Counter(
                f for _, a in recs for f in (a.get("f") or [])).most_common()),
            "reps": reps,
            "ids": ids,
        })

    # 主题之间的边：内容相近（TF-IDF）＋ 真有双链
    # 双链写的是标题，主题里存的是文件名 —— 要先归一，否则永远数出 0 条
    title_to_id = {}
    for f in facts:
        title_to_id[f["title"].lower()] = f["id"]
        title_to_id[f["id"].lower()] = f["id"]
    docs = []
    for t in themes:
        txt = " ".join(
            ((arch.get(i) or {}).get("title") or "") + " " +
            ((arch.get(i) or {}).get("c") or "") + " " +
            ((arch.get(i) or {}).get("q") or "")
            for i in t["ids"][:40])
        docs.append(txt)
    vecs = relations.tfidf(docs) if docs else []
    edges = []
    for a in range(len(themes)):
        for b in range(a + 1, len(themes)):
            sim = relations.cos(vecs[a], vecs[b]) if vecs else 0
            sa = set(themes[a]["ids"])
            sb = set(themes[b]["ids"])
            cross = 0
            for i in themes[a]["ids"]:
                for l in by_id[i]["links_out"]:
                    if title_to_id.get(l.lower()) in sb:
                        cross += 1
            if sim >= 0.10 or cross >= 2:
                edges.append([a, b, round(sim, 3), cross])

    totals = {
        "notes": len(facts),
        "span": [facts[0]["date"], facts[-1]["date"]] if facts else ["", ""],
        "pos": sum(t["pos"] for t in themes),
        "neu": sum(t["neu"] for t in themes),
        "neg": sum(t["neg"] for t in themes),
        "insight": sum(t["insight"] for t in themes),
        "act": sum(t["act"] for t in themes),
        "done": sum(t["done"] for t in themes),
        "words": sum(t["words"] for t in themes),
        "idle_all": max(0, (today - analyze.datetime.date.fromisoformat(
            facts[-1]["date"])).days) if facts else 0,
        "fn": dict(collections.Counter(
            f for a in arch.values() for f in (a.get("f") or [])).most_common()),
        "drivers": [[k, c] for k, c in collections.Counter(
            d for a in arch.values() for d in (a.get("d") or [])).most_common(10)],
        "brakes": [[k, c] for k, c in collections.Counter(
            b for a in arch.values() for b in (a.get("b") or [])).most_common(10)],
    }
    return themes, edges, totals, arch


# ── 特质：一次调用，全库归纳 ────────────────────────────────
def trait_prompt(themes, totals):
    lines = []
    for k, t in enumerate(themes):
        cs = [r["c"] for r in t["reps"] if r.get("c")]
        lines.append("[%d] %s（%d 篇 / 正%d 中%d 负%d / 想%d 做%d / 停了%d天）\n    代表主张：%s"
                     % (k, t["name"], t["n"], t["pos"], t["neu"], t["neg"],
                        t["insight"], t["act"], t["idle"], " ｜ ".join(cs)))
    fn = totals["fn"]
    drv = " ｜ ".join("%s×%d" % (k, c) for k, c in totals["drivers"][:8])
    brk = " ｜ ".join("%s×%d" % (k, c) for k, c in totals["brakes"][:8])
    return f"""你在读一个人写了 {totals['notes']} 篇笔记（{totals['span'][0]} 到 {totals['span'][1]}），
要归纳出**这个人的特质**。特质不是形容词，是「反复出现的做法」或「一直在起作用的机制」。

他的笔记分成这些主题：
{chr(10).join(lines)}

全库出现最多的「驱动」：{drv}
全库出现最多的「阻碍」：{brk}
认知功能线索计数（行为计数的结果，不是类型判定）：{json.dumps(fn, ensure_ascii=False)}

任务：归纳 8~14 条特质。每条：
- name：≤6 字的名词或动宾短语，必须是这个库里的说法，不是心理学术语
- line：≤26 字，说清这个特质具体长什么样（做法，不是评价）
- kind：从 engine / struct / friction / cost 里选一个
  engine＝什么推着他动   struct＝他怎么处理信息、怎么下判断
  friction＝什么让他停或空转   cost＝他的长板带来的背面代价
- themes：这条特质主要出现在哪几个主题，填上面方括号里的**数字**，1~4 个
- ev：这条特质的证据笔记编号，2~4 个（清单里真实存在的编号）

硬规则（违反即作废）：
1. 不许写换谁都成立的句子（「你善于思考」「你很有创造力」「你比较敏感」）。
2. 不许给建议、不许说「可以试试」「应该」。
3. name 不许和主题名重复——主题是「写了什么」，特质是「他怎么做」。
4. kind 里 engine 和 friction 各至少 2 条，cost 至少 1 条。
5. 只输出 JSON。

笔记清单（编号 ｜ 主张 ｜ 原话）：
{json.dumps([{"n": "n%d" % (k + 1), "c": (a.get("c") or ""), "q": (a.get("q") or "")}
             for k, a in enumerate(_POOL) if a.get("c")][:120], ensure_ascii=False, separators=(',', ':'))}

输出：
{{"headline":"一句话说这个人最要紧的地方（≤30字，判断不是评价）",
 "traits":[{{"name":"","line":"","kind":"engine","themes":[0,3],"ev":["n12","n87"]}}]}}"""


_POOL = []


def gen_traits(themes, totals, arch, by_order, model):
    global _POOL
    _POOL = by_order
    raw = analyze.call_api([
        {"role": "system", "content":
         "你是严格的观察者。只根据给定材料归纳，不编造，不给建议，不写通用人格描述。"},
        {"role": "user", "content": trait_prompt(themes, totals)},
    ], model=model, max_tokens=3500, timeout=240)

    try:
        obj = json.loads(raw.strip().strip("`").replace("json\n", "", 1))
    except Exception:
        cands = re.findall(r"\{[\s\S]*\}", raw)
        obj = None
        for s in sorted(cands, key=len, reverse=True):
            try:
                obj = json.loads(s)
                break
            except Exception:
                continue
        if obj is None:
            raise ValueError("特质归纳没返回 JSON")

    valid_n = {"n%d" % (i + 1) for i in range(len(by_order))}
    RE_ADVICE = analyze.RE_ADVICE
    traits, dropped = [], []
    for it in obj.get("traits") or []:
        name = re.sub(r"\s+", "", str(it.get("name") or ""))[:8]
        line = str(it.get("line") or "").strip()[:30]
        kind = it.get("kind") if it.get("kind") in KINDS else "struct"
        if not name or not line:
            continue
        if RE_ADVICE.search(line):
            dropped.append(name + "（写成了建议）")
            continue
        ths = [int(x) for x in (it.get("themes") or []) if str(x).isdigit() and 0 <= int(x) < len(themes)][:4]
        ev = [e for e in (it.get("ev") or []) if e in valid_n][:4]
        if not ths or not ev:
            dropped.append(name + "（没有落在具体主题或没有证据）")
            continue
        # 证据必须真的属于它挂的主题，否则这条关系是编的
        ev_recs = []
        for e in ev:
            rec = by_order[int(e[1:]) - 1]
            tid = next((k for k, t in enumerate(themes) if rec["id"] in t["ids"]), None)
            if tid is not None and tid not in ths:
                ths.append(tid)
            ev_recs.append({"id": rec["id"], "title": rec["title"],
                            "c": rec.get("c") or "", "q": rec.get("q") or ""})
        traits.append({"name": name, "line": line, "kind": kind,
                       "themes": sorted(set(ths)), "ev": ev_recs,
                       "x": next((rec.get("x") for e in ev
                                  for rec in [by_order[int(e[1:]) - 1]] if rec.get("x")), "")})

    return {"headline": (obj.get("headline") or "").strip()[:40],
            "traits": traits, "dropped": dropped}


def build(root, force=False, model="gpt-6.2-sol"):
    base = os.path.basename(os.path.normpath(root))
    fp = os.path.join(CACHE, "profile-%s.json" % base)
    if os.path.isfile(fp) and not force:
        print("已存在 %s（--force 覆盖）" % fp)
        return

    themes, edges, totals, arch = build_stats(root)
    print("主题 %d 个 / 笔记 %d 篇 / 主题间边 %d 条" % (len(themes), totals["notes"], len(edges)))
    for t in themes:
        print("  %-14s %3d篇 正%d 中%d 负%d 停了%d天" %
              (t["name"], t["n"], t["pos"], t["neu"], t["neg"], t["idle"]))

    # 特质归纳用的编号池：每主题按被引取前若干条，保证每个主题都有代表
    by_order = []
    for t in themes:
        for i in t["ids"][:12]:
            by_order.append(arch.get(i) or {"id": i, "title": i})
    print("编号池 %d 条，开始归纳特质…" % len(by_order))
    tr = gen_traits(themes, totals, arch, by_order, model)
    print("特质 %d 条，丢弃 %d 条" % (len(tr["traits"]), len(tr["dropped"])))
    for x in tr["traits"]:
        print("  [%s] %s —— %s（挂 %d 主题 / %d 证据）"
              % (x["kind"], x["name"], x["line"], len(x["themes"]), len(x["ev"])))

    out = {
        "v": V, "root": root, "model": model,
        "headline": tr["headline"], "totals": totals,
        "themes": [{k: v for k, v in t.items() if k != "ids"} for t in themes],
        "traits": tr["traits"], "dropped": tr["dropped"],
        "theme_edges": edges,
    }
    with open(fp, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False)
    print("→", fp)


def build_data(root, force=False, model="gpt-6.2-sol"):
    """给网页用：有缓存直接给；没有就现场生成一次（约 30 秒）。
    这里绝不默默重算 —— 打开页面不该产生费用。"""
    base = os.path.basename(os.path.normpath(root))
    fp = os.path.join(CACHE, "profile-%s.json" % base)
    if os.path.isfile(fp) and not force:
        with open(fp, encoding="utf-8") as f:
            return json.load(f)
    e_fp = os.path.join(CACHE, "enrich-%s.json" % base)
    if not os.path.isfile(e_fp):
        return {"error": "还没有结构化档案：先跑 python enrich.py"}
    build(root, force=True, model=model)
    with open(fp, encoding="utf-8") as f:
        return json.load(f)


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=r"D:/笔记")
    ap.add_argument("--model", default="gpt-6.2-sol")
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args()
    build(os.path.abspath(a.root), a.force, a.model)


if __name__ == "__main__":
    main()
