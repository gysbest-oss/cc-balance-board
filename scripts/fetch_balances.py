#!/usr/bin/env python3
"""GitHub Actions 定时任务：读取 CC_BALANCES_CONFIG 密钥，查询所有 New-Api 余额站并生成 site/balances.json（只含余额数据，不含访问令牌）。"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "site" / "balances.json"
HTTP_TIMEOUT = 12.0
QUOTA_PER_USD = 500000.0


def _check_public_url(url: str) -> str:
    parts = urllib.parse.urlsplit(url)
    host = (parts.hostname or "").strip("[]").lower().rstrip(".")
    if parts.scheme not in ("http", "https") or not host:
        raise ValueError("only http/https allowed")
    if host == "localhost" or host.endswith(".localhost") or host.endswith(".local"):
        raise ValueError("local hosts refused")
    try:
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        raise ValueError("bad port") from None
    try:
        literal = ipaddress.ip_address(host)
        infos = [(socket.AF_INET6 if literal.version == 6 else socket.AF_INET, host)]
    except ValueError:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    for info in infos:
        ip = ipaddress.ip_address(str(info[4][0]).split("%")[0])
        if (not ip.is_global or ip.is_private or ip.is_loopback or ip.is_link_local
                or ip.is_multicast or ip.is_reserved or ip.is_unspecified):
            raise ValueError("non-public address refused")
    return url


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    max_redirections = 3

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _check_public_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _SafeRedirect())


def _num(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def _host_of(url: str) -> str:
    p = urllib.parse.urlsplit(url)
    h = p.hostname or "?"
    return f"{h}:{p.port}" if p.port else h


def _display_base(base: str) -> str:
    p = urllib.parse.urlsplit(base)
    host = p.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    if p.port:
        host = f"{host}:{p.port}"
    return f"{p.scheme}://{host}{p.path.rstrip('/')}"


def _alt_base(base: str, website: str) -> str:
    p = urllib.parse.urlsplit(base)
    host = p.hostname or ""
    if host.startswith("api.") and len(host) > 4:
        alt_host = host[4:]
        netloc = alt_host + (f":{p.port}" if p.port else "")
        return urllib.parse.urlunparse((p.scheme, netloc, p.path.rstrip("/"), "", "", ""))
    site = (website or "").strip().rstrip("/")
    if site.startswith(("http://", "https://")) and site != base.rstrip("/"):
        return site
    return ""


def _explain_http(code: int, body: str) -> str:
    low = (body or "").lower()
    if code == 401:
        if "expired" in low:
            return "访问令牌已过期（401）"
        if "invalid access token" in low or "unauthorized" in low:
            return "访问令牌无效（401）"
        return "未授权（401）"
    if code == 403:
        return "被拒绝访问（403）"
    if code == 404:
        return "接口 404（baseUrl 可能填错）"
    if code == 429:
        return "请求过于频繁（429）"
    if code >= 500:
        return f"站点服务器错误（{code}）"
    return f"HTTP {code}"


def _explain_payload(payload: dict) -> str:
    msg = str(payload.get("message") or payload.get("msg") or "").strip()
    code = str(payload.get("code") or "")
    low = (code + " " + msg).lower()
    if "expired" in low:
        return "访问令牌已过期"
    if "invalid access token" in low or "unauthorized" in low:
        return "访问令牌无效"
    short = msg[:60] if msg else (code[:40] or "接口返回 success=false")
    return f"接口返回失败：{short}"


def _query_one(item: dict) -> dict:
    started = time.perf_counter()
    base = str(item.get("base") or "").strip().rstrip("/")
    token = str(item.get("token") or "").strip()
    uid = str(item.get("uid") or "").strip()
    out = {
        "id": item.get("id", ""), "app": item.get("app", ""), "name": item.get("name", ""),
        "website": item.get("website", ""), "base": _display_base(base) if base else "",
        "host": (urllib.parse.urlsplit(base).hostname or "") if base else "",
        "group": "", "ok": False, "remaining": None, "used": None, "total": None,
        "error": None, "http": None, "latencyMs": 0, "sortIndex": item.get("sortIndex", 0),
    }
    if not base:
        out["error"] = "未配置 baseUrl"
        return out
    if not token:
        out["error"] = "未配置 accessToken"
        return out

    headers = {"Content-Type": "application/json", "Authorization": "Bearer " + token, "User-Agent": "cc-switch/1.0"}
    if uid:
        try:
            uid.encode("latin-1")
            headers["New-Api-User"] = uid
        except UnicodeEncodeError:
            pass

    bases = [base]
    alt = _alt_base(base, str(item.get("website") or ""))
    if alt and alt.rstrip("/") != base.rstrip("/"):
        bases.append(alt)
    errors: list[str] = []
    for b in bases:
        url = b.rstrip("/") + "/api/user/self"
        try:
            _check_public_url(url)
        except Exception as exc:
            errors.append(f"{_host_of(url)}: {exc}")
            continue
        for attempt in (1, 2):
            try:
                req = urllib.request.Request(url, headers=headers)
                with OPENER.open(req, timeout=HTTP_TIMEOUT) as resp:
                    status = resp.status
                    raw = resp.read(1024 * 1024 + 1)
                    if len(raw) > 1024 * 1024:
                        errors.append("响应过大")
                        break
                try:
                    payload = json.loads(raw.decode("utf-8", "replace"))
                except ValueError:
                    errors.append("返回的不是 JSON")
                    break
                if isinstance(payload, dict) and payload.get("success") and isinstance(payload.get("data"), dict):
                    d = payload["data"]
                    remaining = _num(d.get("quota")) / QUOTA_PER_USD
                    used = _num(d.get("used_quota")) / QUOTA_PER_USD
                    out.update(
                        ok=True, remaining=round(remaining, 2), used=round(used, 2),
                        total=round(remaining + used, 2), group=str(d.get("group") or ""),
                        http=status, error=None, base=_display_base(b),
                        host=urllib.parse.urlsplit(b).hostname or "",
                        latencyMs=int((time.perf_counter() - started) * 1000),
                    )
                    return out
                errors.append(_explain_payload(payload) if isinstance(payload, dict) else "接口返回格式异常")
                out["http"] = status
                break
            except urllib.error.HTTPError as exc:
                body = ""
                try:
                    body = exc.read(2048).decode("utf-8", "replace")
                except Exception:
                    pass
                out["http"] = exc.code
                if 500 <= exc.code < 600 and attempt == 1:
                    time.sleep(0.4)
                    continue
                errors.append(_explain_http(exc.code, body))
                break
            except (urllib.error.URLError, TimeoutError, socket.timeout, OSError) as exc:
                reason = getattr(exc, "reason", exc)
                text = str(reason).lower()
                if "timed out" in text or isinstance(reason, (TimeoutError, socket.timeout)):
                    msg = "连接超时"
                elif "ssl" in text or "tls" in text:
                    msg = "SSL 握手失败"
                else:
                    msg = "连接失败"
                if attempt == 1:
                    time.sleep(0.6)
                    continue
                errors.append(msg)
                break
    out["latencyMs"] = int((time.perf_counter() - started) * 1000)
    if errors:
        out["error"] = "主地址 " + errors[0] + "；备用 " + errors[-1] if len(bases) > 1 and len(errors) >= 2 else (errors[-1] if errors else "查询失败")
    else:
        out["error"] = "查询失败"
    return out


def main() -> int:
    raw = os.environ.get("CC_BALANCES_CONFIG") or ""
    if not raw.strip():
        print("CC_BALANCES_CONFIG secret is empty", file=sys.stderr)
        return 1
    cfg = json.loads(raw)
    providers = cfg.get("providers") if isinstance(cfg, dict) else None
    if not isinstance(providers, list) or not providers:
        print("CC_BALANCES_CONFIG has no providers", file=sys.stderr)
        return 1
    excluded = cfg.get("excluded") if isinstance(cfg, dict) else []
    if not isinstance(excluded, list):
        excluded = []

    workers = min(12, len(providers))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(_query_one, providers))
    ok_items = [p for p in results if p["ok"]]
    lowest = min(ok_items, key=lambda p: p["remaining"]) if ok_items else None
    data = {
        "ok": True,
        "updatedAt": int(time.time() * 1000),
        "ttl": 0,
        "summary": {
            "totalRemaining": round(sum(p["remaining"] for p in ok_items), 2),
            "okCount": len(ok_items),
            "errorCount": len(results) - len(ok_items),
            "totalCount": len(results),
            "lowest": {"name": lowest["name"], "remaining": lowest["remaining"]} if lowest else None,
        },
        "providers": results,
        "excluded": excluded,
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    print(f"wrote {OUT.name}: {len(results)} providers, {len(ok_items)} ok, {len(results) - len(ok_items)} errors")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
