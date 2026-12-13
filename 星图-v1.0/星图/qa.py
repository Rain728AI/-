"""
「问—答—证据」实验：只用 markdown 正文，不依赖任何手工结构。

刻意不读的东西：frontmatter 里的 type / 色彩 / 对象 / importance、双链、聚类缓存。
所以同一份代码，任何人的笔记目录都能跑。

用法：
  python qa.py --q 0            # 跑第 0 个问题（库根读 config.json）
  python qa.py --q 0 --demo     # 同样的流程跑 demo-notes
  python qa.py --list           # 看问题列表
"""

import argparse
import datetime
import json
import os
import re
import sys
import time

sys.stdout.reconfigure(encoding="utf-8")

import analyze as AZ      # 复用 call_api / read_conf
import relations as RL

HERE = os.path.dirname(os.path.abspath(__file__))

# 入口问题。产品里这些由模型从库里自动抽；这里先手写几个真问题来试效果。
QUESTIONS = [
    "我反复在写的，其实是同一件事吗？",
    "为什么我总在快要完成的时候停下来？",
    "哪些事我一直在准备，但从来没真正开始？",
    "我写的东西里，有哪些说法前后是打架的？",
]

RE_FM = re.compile(r"^---\s*\n.*?\n---\s*\n", re.S)
RE_HEAD = re.compile(r"^#\s+(.+)$", re.M)
RE_FENCE = re.compile(r"```.*?```", re.S)
RE_CLEAN = re.compile(r"[\s\W_]+")


def norm(s):
    return RE_CLEAN.sub("", (s or "").lower())


# ── 读库：只认目录和 md 正文 ────────────────────────────────
def load_lib(root):
    notes = []
    for dp, dns, fns in os.walk(root):
        dns[:] = [d for d in dns if not d.startswith((".", "_")) and d != "归档"]
        for fn in fns:
            if not fn.endswith(".md"):
                continue
            path = os.path.join(dp, fn)
            try:
                raw = open(path, encoding="utf-8", errors="replace").read()
            except Exception:
                continue
            body = RE_FM.sub("", raw)          # 正文用于检索；日期单独留给演变类问题
            body = RE_FENCE.sub("", body).strip()
            if len(norm(body)) < 40:
                continue
            m = RE_HEAD.search(body)
            title = m.group(1).strip() if m else os.path.splitext(fn)[0]
            fm = RE_FM.match(raw)
            dm = re.search(r"\d{4}-\d{2}-\d{2}", (fm.group(0) if fm else "") + " " + fn)
            date = dm.group(0) if dm else datetime.date.fromtimestamp(os.path.getmtime(path)).isoformat()
            notes.append({
                "id": os.path.splitext(fn)[0],
                "title": title,
                "body": body,
                "path": path,
                "dir": os.path.relpath(dp, root),
                "date": date,
            })
    notes.sort(key=lambda n: n["title"])
    return notes


# ── 检索：问题当最后一条 doc，算余弦 ────────────────────────
def search(notes, q, k=12, scope=None):
    """scope 是一组笔记 id（比如当前主题）。给了就往这个范围里偏：
    范围内的相似度加权，范围外的仍可补位——否则换一个主题问，
    出来的还是全库那几篇"万能笔记"。"""
    # 标题重复三次：点名某篇时必须能检到它；正文多带一段，减少只凭开头误判。
    docs = [(n["title"] + " ") * 3 + n["body"][:2200] for n in notes] + [q]
    vecs = RL.tfidf(docs)
    qv = vecs[-1]
    scored = [(RL.cos(v, qv), i) for i, v in enumerate(vecs[:-1])]
    if scope:
        scored = [(s + (0.32 if notes[i]["id"] in scope else 0.0), i)
                  for s, i in scored]
    scored.sort(reverse=True)
    return [notes[i] for s, i in scored[:k] if s > 0.01]


# ── 问 ──────────────────────────────────────────────────────
SYS = """你在读一个人的私人笔记，回答他自己提出的问题。

输出严格 JSON，不要 Markdown 代码围栏：
{"answer":[{"t":"直接回答","w":"这条判断怎样从材料里得出","evidence":[{"src":"n1","q":"逐字原话"}]}]}

回答原则：
1. 先回应问题本身，不把一切问题都改写成"这个人有什么问题"。问题问内容，就分析内容；问人，才分析人。
2. t 必须是具体判断，不是把标题换种说法，也不是"你是一个……的人"。
3. w 要有实质分析：可以比较两篇、梳理演变、盘点完成度、找反例、解释共同机制。只有材料里真的存在冲突时才说冲突，不许为了凑结构硬找矛盾。
4. evidence 放 1~2 条证据。q 必须从 src 那篇逐字复制，不超过 48 个字，不许改写、拼接或加省略号。若 w 声称两篇之间有关系，evidence 必须各引一篇。
5. 没被问建议时，不主动给建议。问题明确问"怎么解决 / 怎么办 / 下一步"时，可以整理笔记里已经出现过的做法，但不补充笔记之外的方案。

通常给 3~5 条；材料只够一条就给一条。宁可少答，不许编造。"""


def error_kind(e):
    s = str(e).lower()
    if "429" in s or "rate limit" in s or "频率限制" in s:
        return "rate_limit"
    if "timeout" in s or "timed out" in s:
        return "timeout"
    return "api"


def ask(notes, q, model="gpt-6.2-sol", k=12, scope=None, hist=None):
    """问答。超时后用较小上下文再试一次；限流不立即重试，避免白白多等。
    hist = 之前的问答轮 [{q, ts:[判断...]}]，给了就是追问：承接已有判断往下推进。"""
    t0 = time.time()
    raw = None
    last = None
    picked = []
    kind = "api"
    for attempt, kk in enumerate((k, 8)):
        picked = search(notes, q, kk, scope=scope)
        pool = []
        for i, n in enumerate(picked, 1):
            pool.append({
                "n": "n%d" % i,
                "title": n["title"],
                "date": n.get("date", ""),
                "text": n["body"][:1300],
            })
        hist_txt = ""
        if hist:
            lines = ["之前的问答（这是追问：先承接这些判断往下推进，"
                     "不要重复已经说过的，除非是为了修正它）："]
            for h in hist[-3:]:
                lines.append("问：" + str(h.get("q") or ""))
                for t in (h.get("ts") or [])[:5]:
                    lines.append("- " + str(t))
            hist_txt = "\n".join(lines) + "\n\n"
        msg = [
            {"role": "system", "content": SYS},
            {"role": "user", "content":
                hist_txt +
                "问题：%s\n\n笔记（编号 ｜ 标题 ｜ 日期 ｜ 正文）：\n%s"
                % (q, json.dumps(pool, ensure_ascii=False, separators=(",", ":")))},
        ]
        try:
            raw = AZ.call_api(msg, model=model, max_tokens=3000, timeout=110)
            if attempt:
                print("    第 2 次（%d 篇）成功" % kk)
            break
        except Exception as e:
            last = e
            kind = error_kind(e)
            print("    第 %d 次调用失败（%d 篇）：%s" % (attempt + 1, kk, e))
            if kind == "rate_limit":
                break
            time.sleep(1.5)
    dt = time.time() - t0
    if raw is None:
        msg = ("当前模型达到频率限制，这次没有调用成功。请等限额恢复后再问，或更换模型。"
               if kind == "rate_limit" else
               "模型接口这次没返回（超时或网关报错）。若是超时，已用较小上下文重试过一次。")
        return {"q": q, "err": msg, "err_type": kind,
                "detail": str(last)[:240], "dt": dt, "picked": picked}

    data = None
    m = re.search(r"\{.*\}", raw, re.S)
    if m:
        try:
            data = json.loads(m.group(0))
        except Exception:
            data = None
    if data is None:
        return {"q": q, "err": "模型返回了内容，但结构无法解析；这不是笔记材料不足。",
                "err_type": "parse", "raw": raw[:400], "dt": dt, "picked": picked}

    out = []
    dropped = 0
    quote_dropped = 0
    for it in (data.get("answer") or [])[:6]:
        t = (it.get("t") or "").strip()
        w = (it.get("w") or "").strip()
        raw_evs = it.get("evidence")
        if not isinstance(raw_evs, list):
            raw_evs = [{"src": it.get("src"), "q": it.get("q")}]
        evs = []
        for ev in raw_evs[:2]:
            if not isinstance(ev, dict):
                continue
            qq = (ev.get("q") or "").strip().strip("「」\"'")
            src = (ev.get("src") or "").strip()
            try:
                idx = int(src.lstrip("nN")) - 1
            except Exception:
                idx = -1
            hit = picked[idx] if 0 <= idx < len(picked) else None
            ok = bool(hit) and bool(qq) and norm(qq) in norm(hit["body"])
            if not ok:
                quote_dropped += 1
                continue
            evs.append({"q": qq, "src": hit["title"], "id": hit["id"],
                        "dir": hit["dir"], "date": hit.get("date", "")})
        # 没有一条能逐字核验的证据，就整条不出现在页面上。
        if not t or not evs:
            dropped += 1
            continue
        out.append({"t": t, "w": w, "evidence": evs,
                    "q": evs[0]["q"], "src": evs[0]["src"],
                    "id": evs[0]["id"], "dir": evs[0]["dir"], "ok": True})
    return {"q": q, "answer": out, "empty": not out,
            "dropped": dropped, "quote_dropped": quote_dropped,
            "dt": dt, "picked": picked, "model": model}


def show(res):
    print("\n" + "=" * 78)
    print("问题：%s" % res["q"])
    if res.get("err"):
        print("  失败：%s" % res["err"])
        print("  原始返回：%s" % res.get("raw"))
        return
    print("  耗时 %.1fs ｜ 检索 %d 篇 ｜ 出 %d 条"
          % (res["dt"], len(res["picked"]), len(res["answer"])))
    for i, a in enumerate(res["answer"], 1):
        print("\n  [%d] %s" % (i, a["t"]))
        if a["w"]:
            print("      机制：%s" % a["w"])
        for ev in a.get("evidence") or [{"q": a.get("q"), "src": a.get("src"), "dir": a.get("dir")}]:
            print("      原话：%s" % ev.get("q", ""))
            print("      出处：%s（%s）" % (ev.get("src", ""), ev.get("dir", "")))
    if res.get("dropped"):
        print("\n  无有效证据而整条删去：%d 条；无效引文：%d 条"
              % (res["dropped"], res.get("quote_dropped", 0)))
    print("\n  检索命中：%s" % "、".join(n["title"][:12] for n in res["picked"][:8]))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--q", type=int, default=0)
    ap.add_argument("--demo", action="store_true")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--model", default="gpt-6.2-sol")
    a = ap.parse_args()

    if a.list:
        for i, q in enumerate(QUESTIONS):
            print("%d  %s" % (i, q))
        return

    if a.demo:
        root = os.path.join(HERE, "demo-notes")
    else:
        root = json.load(open(os.path.join(HERE, "config.json"), encoding="utf-8"))["root"]

    notes = load_lib(root)
    print("库：%s" % root)
    print("篇数：%d（只读正文，未使用 frontmatter / 双链）" % len(notes))

    q = QUESTIONS[a.q % len(QUESTIONS)]
    res = ask(notes, q, model=a.model)
    show(res)

    tag = "demo" if a.demo else "self"
    os.makedirs(os.path.join(HERE, "_cache"), exist_ok=True)
    fn = "_cache/qa-%s-%d.json" % (tag, a.q % len(QUESTIONS))
    json.dump(res, open(fn, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print("\n  已存 %s" % fn)


if __name__ == "__main__":
    main()
