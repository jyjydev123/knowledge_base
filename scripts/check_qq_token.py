#!/usr/bin/env python
"""只验 QQ 凭证与接入点，**不建长连接**

为什么单独一个脚本：真机第一次接不上时最容易混在一起的两件事是
  ① appid/secret 不对（换不到 access_token）
  ② 网关协议/意图位不对（换到票但连不上或连上不收消息）
长连接把两件事揉在一条日志里，得翻半天。这个脚本只做到 ①，
外加把 GET /gateway 返回的 wss 地址打出来（②的第一手证据）。

安全：access_token **只打长度和剩余秒数**，绝不打印内容——它能直接调你的机器人接口。

用法（项目根）：
    .venv/bin/python scripts/check_qq_token.py
"""

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.config import settings  # noqa: E402


def line(ok: bool, name: str, detail: str) -> None:
    print(f'{"OK" if ok else "!!"}  {name:14s} {detail}')


async def main() -> int:
    parser = argparse.ArgumentParser(description='验 QQ 凭证与网关接入点（不建长连接）')
    parser.add_argument('--sandbox', action='store_true', help='强制按沙箱域名试（不改动 .env）')
    args = parser.parse_args()

    if not settings.qq_bot_credentials_ready:
        line(False, '凭证', '.env 里 QQ_BOT_APP_ID / QQ_BOT_APP_SECRET 有一个是空的')
        return 1
    line(True, '凭证', f'app_id 长度={len(settings.QQ_BOT_APP_ID.strip())} '
                      f'secret 长度={len(settings.QQ_BOT_APP_SECRET.strip())} '
                      f'（值不打印）')

    from qqpybot.client import QQAPIError, QQClient

    sandbox = args.sandbox or bool(settings.QQ_BOT_SANDBOX)
    line(True, '环境', '沙箱' if sandbox else '正式')
    api = QQClient(settings.QQ_BOT_APP_ID.strip(), settings.QQ_BOT_APP_SECRET.strip(), sandbox=sandbox)

    try:
        token = await api.access_token()
    except QQAPIError as exc:
        line(False, '换票', f'HTTP {exc.status} code={exc.code} trace={exc.trace_id}')
        print('   → 多半是 appid/secret 错、应用未上线，或者沙箱/正式用反了（试试 --sandbox）')
        return 1
    except Exception as exc:  # noqa: BLE001 - 网络/DNS/超时都归到"取不到票"
        line(False, '换票', f'{type(exc).__name__}: {str(exc)[:160]}')
        print('   → 本机出不了网、DNS 不通，或者平台域名变了')
        return 1

    line(True, '换票', f'拿到 access_token（长度={len(token)}，内容不打印）'
                       '  ← 说明 appid/secret 与在线状态都没问题')

    try:
        info = await api.call('gateway_get')
    except Exception as exc:  # noqa: BLE001
        line(False, '网关地址', f'{type(exc).__name__}: {str(exc)[:160]}')
        print('   → 票都拿到了还取不到地址：权限或后台配置问题，见 docs/QQBOT.md §7')
        return 1
    url = str((info or {}).get('url') or (info or {}).get('wss') or '')
    if not url.startswith('wss://'):
        line(False, '网关地址', f'返回的不是 wss 地址：{url[:80] or "(空)"}')
        return 1
    line(True, '网关地址', url)
    print()
    print('结论：凭证与接入点都通。下一步是起服务后拉起长连接（网页「我的 → QQ 机器人」或')
    print('      POST /api/v1/qqchat/gateway/start），然后看 /health 的 qq_bot.connected。')
    return 0


if __name__ == '__main__':
    raise SystemExit(asyncio.run(main()))
