r"""一键生成水源社区（shuiyuan.sjtu.edu.cn）只读 User-Api-Key（Discourse 官方标准 RSA 授权流）。

用法：
    .\.venv\Scripts\python.exe .\scripts\get_shuiyuan_key.py
"""

import base64
import json
from pathlib import Path
import secrets
from urllib.parse import urlencode
import webbrowser

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa


ROOT = Path(__file__).resolve().parent.parent
ENV_PATH = ROOT / ".env"


def update_env_file(api_key: str, client_id: str):
    lines = ENV_PATH.read_text(encoding="utf-8").splitlines() if ENV_PATH.is_file() else []
    updates = {
        "SHUIYUAN_USER_API_KEY": api_key,
        "SHUIYUAN_USER_API_CLIENT_ID": client_id,
    }
    found = set()
    new_lines = []
    for line in lines:
        key = line.split("=", 1)[0].strip() if "=" in line and not line.lstrip().startswith("#") else ""
        if key in updates:
            new_lines.append(f"{key}={updates[key]}")
            found.add(key)
        else:
            new_lines.append(line)
    for key, val in updates.items():
        if key not in found:
            new_lines.append(f"{key}={val}")
    ENV_PATH.write_text("\n".join(new_lines) + "\n", encoding="utf-8")


def main():
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_pem = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("ascii")

    client_id = f"sjtu-daily-radar-{secrets.token_hex(8)}"
    nonce = secrets.token_hex(16)
    params = {
        "application_name": "交大个人情报雷达(只读)",
        "client_id": client_id,
        "scopes": "read",
        "public_key": public_pem,
        "nonce": nonce,
    }
    auth_url = "https://shuiyuan.sjtu.edu.cn/user-api-key/new?" + urlencode(params)

    print("=" * 70)
    print("步骤 1：请在已登录水源社区的浏览器中打开以下授权链接并点击【授权/Authorize】：")
    print(auth_url)
    print("=" * 70)
    try:
        webbrowser.open(auth_url)
        print("（已尝试自动为你打开浏览器；若未弹出，请手动复制上方链接到浏览器）")
    except Exception:
        pass

    print("\n步骤 2：授权成功后，页面会显示一大段 Base64 密文（payload）。")
    print("请完整复制该密文，粘贴到下方后按回车（支持多行，粘贴完输入空行结束）：")
    chunks = []
    while True:
        try:
            line = input().strip()
        except EOFError:
            break
        if not line:
            if chunks:
                break
            continue
        chunks.append(line)

    raw_b64 = "".join(chunks).strip()
    if not raw_b64:
        print("未输入任何密文，已退出。")
        return

    encrypted = base64.b64decode(raw_b64)
    decrypted = private_key.decrypt(encrypted, padding.PKCS1v15())
    data = json.loads(decrypted.decode("utf-8"))
    if data.get("nonce") != nonce:
        raise SystemExit("错误：返回的 nonce 不匹配，请重新运行脚本。")

    api_key = data["key"]
    masked = f"{api_key[:4]}...{api_key[-4:]}" if len(api_key) > 10 else "****"
    print("\n✅ 解密成功！")
    print(f"SHUIYUAN_USER_API_KEY={masked}（已脱敏，完整值仅写入 .env）")
    print(f"SHUIYUAN_USER_API_CLIENT_ID={client_id}")

    choice = input("\n是否直接写入项目根目录的 .env 文件？[Y/n]: ").strip().lower()
    if choice in ("", "y", "yes"):
        update_env_file(api_key, client_id)
        print(f"已写入 {ENV_PATH}")


if __name__ == "__main__":
    main()
