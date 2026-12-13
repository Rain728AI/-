"""
用中转站的生图模型出图。key 从 ../密钥/API-中转站.md 读，不打印。

用法：
    python gen_image.py <模型> <尺寸> <输出文件> < 提示词文件
例：
    python gen_image.py gpt-image-2.6-flare 1536x1024 out.png < prompt.txt
"""

import base64
import json
import os
import re
import sys
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
MD = os.path.join(HERE, "..", "..", "密钥", "API-中转站.md")
BASE = "https://api.openai-next.com/v1"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


def read_key():
    with open(MD, encoding="utf-8") as f:
        text = f.read()
    m = re.search(r"sk-[A-Za-z0-9_\-]{16,}", text)
    if not m:
        raise SystemExit("没在 API-中转站.md 里找到 sk- 开头的密钥")
    return m.group(0)


def post(path, payload):
    req = urllib.request.Request(
        BASE + path,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": "Bearer " + read_key(),
            "Content-Type": "application/json",
            "User-Agent": UA,
            "Accept": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=300) as resp:
        return json.loads(resp.read().decode("utf-8"))


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    model = sys.argv[1]
    size = sys.argv[2]
    out = sys.argv[3]
    prompt = sys.stdin.read().strip()

    payload = {"model": model, "prompt": prompt, "n": 1, "size": size}

    data = post("/images/generations", payload)
    item = (data.get("data") or [{}])[0]
    b64 = item.get("b64_json")
    url = item.get("url")
    if b64:
        raw = base64.b64decode(b64)
    elif url:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=300) as r:
            raw = r.read()
    else:
        print("返回里没有图片:", json.dumps(data, ensure_ascii=False)[:600])
        sys.exit(1)

    with open(out, "wb") as f:
        f.write(raw)
    print("%s  %.0f KB" % (out, len(raw) / 1024.0))


if __name__ == "__main__":
    main()
