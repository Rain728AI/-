"""
算笔记之间的「真实关系」，供两处用：
  1. cluster.py 把分错/太小的小簇并回最像的组
  2. 星图布局把内容相近的星拉近（不画线，只影响位置）

中文没有空格，用字符 bigram + TF-IDF 余弦。不需要装任何库。
"""

import collections
import math
import re

RE_CLEAN = re.compile(r"[\s\W_]+")


def tokens(text):
    """切成字符 bigram：'自我认知' -> 自我 / 我认 / 认知"""
    t = RE_CLEAN.sub("", text or "")
    if len(t) < 2:
        return collections.Counter()
    return collections.Counter(t[i:i + 2] for i in range(len(t) - 1))


def tfidf(docs):
    tfs = [tokens(d) for d in docs]
    df = collections.Counter()
    for tf in tfs:
        for k in tf:
            df[k] += 1
    n = max(1, len(docs))

    vecs = []
    for tf in tfs:
        total = sum(tf.values()) or 1
        v = {}
        for k, c in tf.items():
            v[k] = (c / total) * (math.log((n + 1) / (df[k] + 1)) + 1.0)
        norm = math.sqrt(sum(x * x for x in v.values())) or 1.0
        vecs.append({k: x / norm for k, x in v.items()})
    return vecs


def cos(a, b):
    if len(a) > len(b):
        a, b = b, a
    return sum(x * b.get(k, 0.0) for k, x in a.items())


def pairs(vecs, top_k=4, min_sim=0.14, max_pairs=60):
    """每篇取最像的 top_k 篇；同一对只留一次。返回 [(i, j, sim)]。"""
    n = len(vecs)
    out = []
    seen = set()
    for i in range(n):
        sims = []
        for j in range(n):
            if i == j:
                continue
            s = cos(vecs[i], vecs[j])
            if s >= min_sim:
                sims.append((s, j))
        sims.sort(reverse=True)
        for s, j in sims[:top_k]:
            key = (i, j) if i < j else (j, i)
            if key in seen:
                continue
            seen.add(key)
            out.append((key[0], key[1], round(s, 4)))
            if len(out) >= max_pairs * n:
                return out
    return out


def nearest_group(vecs, i, groups, member_of):
    """
    vecs: 全库 TF-IDF 向量；i: 要归属的笔记下标；
    groups: [{'name':..,'ids':[idx..]}]（下标）；member_of: idx -> 组名
    返回最像的组名（按该组内最相似的 3 篇平均）。
    """
    best, best_s = None, -1.0
    sims_to = collections.defaultdict(list)
    for g in groups:
        for j in g["ids"]:
            if j == i:
                continue
            sims_to[g["name"]].append(cos(vecs[i], vecs[j]))
    for name, arr in sims_to.items():
        arr.sort(reverse=True)
        s = sum(arr[:3]) / min(3, len(arr))
        if s > best_s:
            best, best_s = name, s
    return best, best_s
