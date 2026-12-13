# -*- coding: utf-8 -*-
"""
结构化抽取：把每篇笔记变成一个「可统计、可连边」的档案。

为什么要它：星图原来只能分析"标题 + 日期 + 字数 + 双链 + 主题"，
能算出「什么时候写得多」，但算不出「在写什么、为什么动、为什么停」。
所以先做一层抽取，把每篇笔记压成固定字段。

字段分两半：

  A. 程序读的（零成本，来自 frontmatter，模型不参与）
     type / status / importance / 对象 / 色彩 / done / plan / 人链

  B. 模型读的（要花 API，每篇只出 6 个短字段）
     c  这篇主张什么（≤22 字，判断，不是主题名）
     q  最能代表它的一句原话（≤20 字，**必须逐字摘自正文**）
     f  认知功能线索（只能从 8 个里挑）
     d  什么让它动起来（短语 1~2 条）
     b  什么让它停下（短语 0~2 条）
     x  这篇里的自我矛盾（"我以为…但…"，没有就空）

最关键的一条：q 落盘后会被程序拿回去逐字比对正文，对不上就整条作废。
判断可以错，但引文不能编 —— 这是星图全部可信度的地基。

用法：
    python enrich.py --limit 10            # 只跑 10 篇，先看质量
    python enrich.py                       # 全量（断点续跑，已做过的跳过）
    python enrich.py --restart             # 清空重来
"""

import argparse
import datetime
import json
import os
import re
import sys

import analyze

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(HERE, "_cache")

RE_FM = analyze.RE_FM
RE_FENCE = analyze.RE_FENCE

V = 1
BATCH = 10
BODY_LIMIT = 900          # 每篇给模型看的正文上限

FUNCS = ["Se", "Si", "Ne", "Ni", "Te", "Ti", "Fe", "Fi"]

FN_DESC = """认知功能线索（f）只能填下面 8 个代号，最多 2 个，一个都不像就填空数组：
- Se 当场看/听/动手、即时反应、具体感官
- Si 拿过去经验对照、固定流程、细节回忆、身体状态
- Ne 一次冒出多个可能、跨主题联想、发散、比喻
- Ni 多条线索收成一个判断、长期指向、隐约预判
- Te 外部目标、排期、指标、结果、效率、推动落地
- Ti 拆概念、下定义、改定义、内部逻辑自洽
- Fe 群体氛围、他人需求、关系协调、被看见
- Fi 价值排序、内在感受、什么对我重要、一致性"""

PROMPT = """你在给一个人的笔记做结构化标注。**只标注，不评价，不写建议。**

下面 {n} 篇，逐篇填 6 个字段。宁可留空，也不许编。

字段规则：
1. c（主张）：这篇在主张什么，≤22 字。必须是判断句，不是主题名。
   错：「关于表达的思考」（这是主题名）  对：「话说得多是在逼近一个说不准的意思」
2. q（原话）：从这篇正文里**原样抄**一句最有代表性的话，≤20 字。
   ⚠️ 必须逐字来自正文，一个字都不许改、不许补、不许合并两句。抄不出来就留空字符串。
3. f（认知功能线索）：见下方代号表，最多 2 个，只能填代号。
4. d（驱动）：这篇里什么让他动起来／有劲，短语 ≤12 字，1~2 条。
   用他文里的说法，别用心理学词。例：「从不懂到懂」「有人在旁边看着」「时间快到了」
5. b（阻碍）：这篇里什么让他停下／空转，短语 ≤12 字，0~2 条。没有就空数组。
   例：「要重复做同样的事」「怕被看见」「意义变重了」
6. x（自我矛盾）：这篇里有没有"我以为 A，但实际 B"这种自己打自己的地方。
   有就写成"以为…，实际…"（≤30 字），没有就留空字符串。

{fn_desc}

只输出 JSON，不要解释，不要 markdown 代码块：
{{"items":[{{"i":1,"c":"","q":"","f":[],"d":[],"b":[],"x":""}}]}}

笔记如下（i 是编号，用它对应）：
{body}"""


# ── A 半：程序读的字段 ──────────────────────────────────────
def read_fm(path):
    """只读 frontmatter，取库里已经标好的结构化字段"""
    out = {}
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            text = f.read()
    except Exception:
        return out, ""
    m = RE_FM.match(text)
    body = text[m.end():] if m else text
    if not m:
        return out, body
    fm = m.group(1)
    for line in fm.splitlines():
        mm = re.match(r"^([a-zA-Z_]+)\s*:\s*(.*)$", line)
        if not mm:
            continue
        k, v = mm.group(1), mm.group(2).strip().strip("\"'")
        if k in ("type", "status", "importance", "personal", "source",
                 "done", "plan", "later_at", "inspired_by_ai"):
            out[k] = v
    # 命名空间标签：#对象/我 #色彩/正向 #领域/心理
    for tg in re.findall(r"#([^\s\"'#]+)", fm):
        if "/" not in tg:
            continue
        ns, _, val = tg.partition("/")
        if ns in ("对象", "色彩", "领域", "方法"):
            out.setdefault(ns, []).append(val)
    return out, body


# ── B 半：模型读的字段 ──────────────────────────────────────
def norm(s):
    return re.sub(r"[\s\u3000，。、；：！？,.;:!?\"'“”‘’（）()\[\]【】…—\-·]", "", s or "")


def verify_item(it, body):
    """c/q/f/d/b/x 逐字段验。q 必须能在正文里逐字找到，找不到就作废。"""
    c = re.sub(r"\s+", "", str(it.get("c") or ""))[:24]
    q = str(it.get("q") or "").strip()
    # 引文太长在图上放不下：超 26 字就截成它的前缀（仍是原文的一部分，仍可逐字校验）
    if len(norm(q)) > 26:
        q = norm(q)[:26]
    ok_q = bool(q) and norm(q) in norm(body)
    if not ok_q:
        q = ""

    f = [x for x in (it.get("f") or []) if x in FUNCS][:2]
    d = [str(x).strip()[:14] for x in (it.get("d") or []) if str(x).strip()][:2]
    b = [str(x).strip()[:14] for x in (it.get("b") or []) if str(x).strip()][:2]
    x = str(it.get("x") or "").strip()[:36]
    return {"c": c, "q": q, "q_ok": ok_q, "f": f, "d": d, "b": b, "x": x}


def call_batch(items, model):
    """items: [(编号, 标题, 类型, 日期, 色彩, 对象, 正文)]"""
    body = "\n\n".join(
        "【i=%d】%s | %s | %s | 色彩:%s 对象:%s | %d 字\n%s"
        % (i, t, ty, dt, col, obj, len(bd), bd[:BODY_LIMIT])
        for i, t, ty, dt, col, obj, bd in items
    )
    raw = analyze.call_api([
        {"role": "system", "content":
         "你是标注员，不是评论员。你只从给定文本里摘取和归类，不评价、不建议、不补充文本没有的东西。"},
        {"role": "user", "content": PROMPT.format(
            n=len(items), fn_desc=FN_DESC, body=body)},
    ], model=model, max_tokens=2600, timeout=240)

    try:
        obj = json.loads(raw.strip().strip("`").replace("json\n", "", 1))
    except Exception:
        cands = re.findall(r"\{[\s\S]*?\}", raw)
        obj = None
        for s in sorted(cands, key=len, reverse=True):
            try:
                obj = json.loads(s)
                break
            except Exception:
                continue
        if obj is None:
            raise ValueError("模型没有返回可用 JSON")
    return {int(it["i"]): it for it in obj.get("items", []) if "i" in it}


def run_chunk(chunk, bodies, model, depth=0):
    """跑一批；400 多半是这一批正文太长，拆半重试。返回 ({编号: 结果}, 对应的 chunk)"""
    packed = []
    for k, f in enumerate(chunk, 1):
        fm = f.get("fm") or {}
        packed.append((
            k, f["title"], fm.get("type", "?"), f["date"],
            (fm.get("色彩") or ["?"])[0], (fm.get("对象") or ["?"])[0],
            bodies.get(f["id"], f.get("excerpt", "")),
        ))
    try:
        return call_batch(packed, model), chunk
    except Exception as e:
        if depth < 2 and len(chunk) > 3:
            mid = len(chunk) // 2
            print("拆半重试…", end="", flush=True)
            a, _ = run_chunk(chunk[:mid], bodies, model, depth + 1)
            b, _ = run_chunk(chunk[mid:], bodies, model, depth + 1)
            out = dict(a)
            for k, it in b.items():
                out[mid + k] = it
            return out, chunk
        raise


# ── 主流程 ──────────────────────────────────────────────────
def build(root, limit=None, restart=False, model="gpt-6.2-sol", start=0):
    base = os.path.basename(os.path.normpath(root))
    fp = os.path.join(CACHE, "enrich-%s.json" % base)
    done = {}
    failed = []
    if os.path.isfile(fp) and not restart:
        try:
            with open(fp, encoding="utf-8") as f:
                old = json.load(f)
            if old.get("v") == V:
                done = old.get("items") or {}
                print("已有档案 %d 条，接着做" % len(done))
        except Exception:
            pass

    facts = analyze.collect(root)
    if limit:
        facts = facts[:limit]

    # 先补 A 半：就算模型不跑，frontmatter 也是硬数据
    by_id = {f["id"]: f for f in facts}
    bodies = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not d.startswith(".") and d != "_cache"]
        for fn in filenames:
            if not fn.lower().endswith(".md"):
                continue
            i = os.path.splitext(fn)[0]
            if i in by_id:
                fm, body = read_fm(os.path.join(dirpath, fn))
                by_id[i]["fm"] = fm
                bodies[i] = body

    todo = [f for f in facts if f["id"] not in done]
    print("待做 %d 篇 / 共 %d 篇，每批 %d 篇" % (len(todo), len(facts), BATCH))
    nb = (len(todo) + BATCH - 1) // BATCH

    for bi in range(start, nb):
        chunk = todo[bi * BATCH:(bi + 1) * BATCH]
        t0 = datetime.datetime.now().strftime("%H:%M:%S")
        print("[%s] 批 %d/%d （%d 篇）… " % (t0, bi + 1, nb, len(chunk)),
              end="", flush=True)
        try:
            got, chunk = run_chunk(chunk, bodies, model)
        except Exception as e:
            print("失败：%s" % e)
            failed.append([f["id"] for f in chunk])
            continue

        okq = 0
        for k, f in enumerate(chunk, 1):
            it = got.get(k)
            rec = {"id": f["id"], "title": f["title"], "date": f["date"],
                   "folder": f["folder"], "words": f["words"],
                   "in": f["links_in"], "out": len(f["links_out"]),
                   "fm": f.get("fm") or {}}
            if it:
                v = verify_item(it, bodies.get(f["id"], ""))
                rec.update(v)
                okq += 1 if v["q_ok"] else 0
            done[f["id"]] = rec
        print("引文对上 %d/%d" % (okq, len(chunk)))

        os.makedirs(CACHE, exist_ok=True)
        with open(fp, "w", encoding="utf-8") as fo:
            json.dump({"v": V, "model": model, "root": root,
                       "built": datetime.datetime.now().isoformat(timespec="seconds"),
                       "failed": failed, "items": done}, fo, ensure_ascii=False)

    # 汇总一句话质量报告
    n = len(done)
    nq = sum(1 for r in done.values() if r.get("q_ok"))
    nf = sum(1 for r in done.values() if r.get("f"))
    nd = sum(1 for r in done.values() if r.get("d"))
    nx = sum(1 for r in done.values() if r.get("x"))
    print("\n档案 %d 篇 → %s" % (n, fp))
    print("  引文通过校验 %d 篇（%.0f%%）｜ 有认知功能线索 %d 篇 ｜ 有驱动 %d 篇 ｜ 有自我矛盾 %d 篇"
          % (nq, 100.0 * nq / max(1, n), nf, nd, nx))
    if failed:
        print("  ⚠ %d 批失败（重跑一次会只补这些）：%s"
              % (len(failed), " / ".join("%s(%d篇)" % (x[0][:8], len(x)) for x in failed)))


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=r"D:/笔记")
    ap.add_argument("--model", default="gpt-6.2-sol")
    ap.add_argument("--limit", type=int, default=0, help="只跑前 N 篇（试质量用）")
    ap.add_argument("--start", type=int, default=0, help="从第几批开始（0 起）")
    ap.add_argument("--restart", action="store_true")
    a = ap.parse_args()
    build(os.path.abspath(a.root), a.limit or None, a.restart, a.model, a.start)


if __name__ == "__main__":
    main()
