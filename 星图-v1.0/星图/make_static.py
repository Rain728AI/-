"""
把当前笔记目录打包成一个静态数据文件 web/data.js。
这样 index.html 双击就能打开看，不需要启动服务。

用法：
    python make_static.py                   打包 demo-notes
    python make_static.py --root "D:/笔记"   打包你自己的库
"""

import argparse
import io
import json
import os
import sys

import serve

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "web", "data.js")


def collect_bodies(root):
    bodies = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in serve.SKIP_DIRS and not d.startswith(".")]
        for fn in filenames:
            if not fn.lower().endswith(".md"):
                continue
            path = os.path.join(dirpath, fn)
            nid = os.path.splitext(fn)[0]
            try:
                with open(path, encoding="utf-8", errors="replace") as f:
                    text = f.read()
            except Exception:
                continue
            m = serve.RE_FM.match(text)
            body = text[m.end():] if m else text
            bodies[nid] = body
    return bodies


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=os.path.join(HERE, "demo-notes"))
    args = ap.parse_args()

    root = os.path.abspath(args.root)
    if not os.path.isdir(root):
        print("目录不存在: %s" % root)
        sys.exit(1)

    graph = serve.build_graph(root)
    bodies = collect_bodies(root)

    notes = {}
    for n in graph["nodes"]:
        notes[n["id"]] = {
            "id": n["id"],
            "title": n["title"],
            "tags": n["tags"],
            "body": bodies.get(n["id"], ""),
        }

    payload = {"graph": graph, "notes": notes}
    text = "window.__DATA__ = " + json.dumps(payload, ensure_ascii=False) + ";\n"

    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with io.open(OUT, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)

    size = os.path.getsize(OUT)
    print("已生成: %s" % OUT)
    print("笔记 %d 篇 · 连线 %d 条 · 星座 %d 个 · %.0f KB"
          % (len(graph["nodes"]), len(graph["edges"]), len(graph["groups"]), size / 1024.0))


if __name__ == "__main__":
    main()
