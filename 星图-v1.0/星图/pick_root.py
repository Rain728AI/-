# -*- coding: utf-8 -*-
"""选一个笔记文件夹，记住它。下次启动直接读。

为什么用弹窗而不是让用户输路径：
这个工具是给"用 markdown 写笔记的人"的，不是给会敲命令行的人。
双击 → 选文件夹 → 完事。
"""

import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
CONF = os.path.join(HERE, "config.json")


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        import tkinter as tk
        from tkinter import filedialog
    except Exception as e:
        print("这台电脑的 Python 没有图形界面库：%s" % e)
        print("改用命令行：python serve.py --root 你的笔记文件夹")
        return 1

    root = tk.Tk()
    root.withdraw()
    root.update()
    path = filedialog.askdirectory(title="选择你的笔记文件夹（里面是 .md 文件）")
    root.destroy()

    if not path:
        print("没选，什么也没改。")
        return 1

    path = os.path.normpath(path)
    md = 0
    for dirpath, dirnames, filenames in os.walk(path):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        md += sum(1 for f in filenames if f.lower().endswith(".md"))

    with open(CONF, "w", encoding="utf-8") as f:
        json.dump({"root": path}, f, ensure_ascii=False, indent=1)

    print("已记住：%s（%d 篇 .md）" % (path, md))
    if md == 0:
        print("注意：这个文件夹里没有 .md 文件，星空会很空。")
    print()
    print("下一步：关掉所有「星图」黑窗口，再双击 启动.bat。")
    print("（正在跑的旧窗口不会自动换库，必须重开。）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
