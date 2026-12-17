"""IP 黑白名单：客户端 IP 解析（默认信任代理头）与名单匹配。"""
from __future__ import annotations

import ipaddress
from typing import Any, Iterable


def parse_ip_list(text: str | None) -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    """解析 IP/CIDR 列表（逗号、分号或换行分隔），忽略非法条目。"""
    if not text:
        return []
    normalized = text.replace("\r", "\n").replace(",", "\n").replace(";", "\n").replace("，", "\n")
    networks = []
    for raw in normalized.split("\n"):
        item = raw.strip()
        if not item:
            continue
        try:
            networks.append(ipaddress.ip_network(item, strict=False))
        except ValueError:
            continue
    return networks


def _clean_ip(value: str | None) -> str | None:
    if not value:
        return None
    ip = value.strip()
    if ip.startswith("[") and "]" in ip:  # [IPv6]:port
        ip = ip[1 : ip.index("]")]
    elif ip.count(":") == 1 and "." in ip:  # IPv4:port
        ip = ip.split(":", 1)[0]
    try:
        return str(ipaddress.ip_address(ip))
    except ValueError:
        return None


def resolve_client_ip(headers: dict[str, str] | Any, peer_ip: str | None, trust_proxy_headers: bool) -> str | None:
    """客户端 IP 解析顺序：X-Forwarded-For 第一个 IP → X-Real-IP → TCP 直连 IP。"""
    if trust_proxy_headers:
        xff = headers.get("x-forwarded-for") or headers.get("X-Forwarded-For")
        if xff:
            for part in str(xff).split(","):
                ip = _clean_ip(part)
                if ip:
                    return ip
        xri = headers.get("x-real-ip") or headers.get("X-Real-IP")
        if xri:
            ip = _clean_ip(str(xri))
            if ip:
                return ip
    return _clean_ip(peer_ip)


def is_allowed(policy: str | None, ip_list: str | None, client_ip: str | None) -> bool:
    """按标题的 IP 策略判定是否放行。黑名单优先拒绝；白名单外拒绝；none 全放行。"""
    policy = (policy or "none").lower()
    if policy == "none":
        return True
    networks = parse_ip_list(ip_list)
    try:
        ip = ipaddress.ip_address(client_ip) if client_ip else None
    except ValueError:
        ip = None

    if policy == "blacklist":
        if ip is None:
            return True
        return not any(ip in net for net in networks if net.version == ip.version)
    if policy == "whitelist":
        if ip is None:
            return False
        return any(ip in net for net in networks if net.version == ip.version)
    return True


def validate_ip_list(text: str | None) -> list[str]:
    """返回无法解析的条目，供管理页面保存时校验提示。"""
    bad: list[str] = []
    if not text:
        return bad
    normalized = text.replace("\r", "\n").replace(",", "\n").replace(";", "\n").replace("，", "\n")
    for raw in normalized.split("\n"):
        item = raw.strip()
        if not item:
            continue
        try:
            ipaddress.ip_network(item, strict=False)
        except ValueError:
            bad.append(item)
    return bad


def iter_networks(text: str | None) -> Iterable[str]:
    return [str(n) for n in parse_ip_list(text)]