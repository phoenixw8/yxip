"""
yxip 优化版：优选 Cloudflare IP 采集

改动（相对原版）：
1. 补齐 README 里的 4 个来源 + 原有 2 个，共 6 个源；
2. 校验 IPv4 合法性，并只保留 Cloudflare 官方 IPv4 段；
3. 所有请求加 User-Agent / 超时 / 重试，不再裸 requests.get；
4. 国家查询改用 ip-api 批量接口（一次 100 个），避开 45 次/分钟限速；
5. 新增 443 端口 TCP 测速，同一国家内按延迟从低到高排，测不通的丢掉；
6. 输出格式保持兼容：IP#国旗 国家序号
   例：104.18.81.19#🇨🇦 加拿大1
"""
import ipaddress
import re
import socket
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
from bs4 import BeautifulSoup

# ---------------- 来源（README + 原代码，6 个） ----------------
URLS = [
    "https://api.uouin.com/cloudflare.html",
    "https://ip.164746.xyz",
    "https://cf.vvhan.com/",
    "https://cf.090227.xyz/",
    "https://stock.hostmonit.com/CloudFlareYes",
]

HEADERS = {"User-Agent": "Mozilla/5.0 (yxip/2.0; +https://github.com/phoenixw8/yxip)"}
TIMEOUT = 15
IP_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")

# Cloudflare 官方 IPv4 段（https://www.cloudflare.com/ips/）
CF_NETWORKS = [
    "103.21.244.0/22", "103.22.200.0/22", "103.31.4.0/22",
    "104.16.0.0/13", "104.24.0.0/14", "108.162.192.0/18",
    "131.0.72.0/22", "141.101.64.0/18", "162.158.0.0/15",
    "172.64.0.0/13", "173.245.48.0/20", "188.114.96.0/20",
    "190.93.240.0/20", "197.234.240.0/22", "198.41.128.0/17",
]
CF_NETS = [ipaddress.ip_network(n) for n in CF_NETWORKS]


def is_cf_ip(ip: str) -> bool:
    """合法 IPv4 且在 Cloudflare 官方段内；排除私有/保留地址。"""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    if not isinstance(addr, ipaddress.IPv4Address):
        return False
    if addr.is_private or addr.is_reserved or addr.is_loopback or addr.is_multicast:
        return False
    return any(addr in net for net in CF_NETS)


def fetch(url: str, session: requests.Session, retries: int = 3) -> str:
    last_exc = None
    for attempt in range(retries):
        try:
            r = session.get(url, headers=HEADERS, timeout=TIMEOUT)
            r.raise_for_status()
            return r.text
        except Exception as e:  # noqa: BLE001 - 源站不稳定，逐个源重试
            last_exc = e
            time.sleep(2 ** attempt)
    print(f"抓取失败 {url}: {last_exc}")
    return ""


def collect_ips(session: requests.Session) -> set[str]:
    all_ips: set[str] = set()
    for url in URLS:
        print(f"正在从 {url} 抓取…")
        html = fetch(url, session)
        if not html:
            continue
        soup = BeautifulSoup(html, "html.parser")
        # 不同源结构不同：tr / li / 全文都扫一遍，去重后校验
        texts = [el.get_text() for el in soup.find_all(["tr", "li"])] or [soup.get_text()]
        found = set()
        for text in texts:
            for ip in IP_RE.findall(text):
                if is_cf_ip(ip):
                    found.add(ip)
        print(f"从 {url} 找到 {len(found)} 个有效 CF IP")
        all_ips |= found
    return all_ips


def get_countries(ips: list[str], session: requests.Session) -> dict[str, str]:
    """ip-api 批量查询：一次最多 100 个，lang=zh-CN。"""
    result: dict[str, str] = {}
    for i in range(0, len(ips), 100):
        batch = ips[i:i + 100]
        try:
            r = session.post(
                "http://ip-api.com/batch?lang=zh-CN",
                json=[{"query": ip} for ip in batch],
                timeout=15,
            )
            r.raise_for_status()
            for item in r.json():
                ip = item.get("query", "")
                if item.get("status") == "success":
                    result[ip] = (item.get("countryCode", ""), item.get("country", "未知"))
                else:
                    result[ip] = ("", "未知")
        except Exception as e:  # noqa: BLE001
            print(f"国家查询失败（{len(batch)} 个）: {e}")
            for ip in batch:
                result.setdefault(ip, ("", "未知"))
        time.sleep(1.5)  # 批量接口也要留间隔
    return result


def flag(country_code: str) -> str:
    if not country_code:
        return "🏴"
    return "".join(chr(ord(c) + 127397) for c in country_code.upper())


def measure_latency(ip: str, timeout: float = 3.0) -> float | None:
    """TCP 连 443 端口测延迟（毫秒），连不上返回 None。"""
    start = time.monotonic()
    try:
        with socket.create_connection((ip, 443), timeout=timeout):
            return (time.monotonic() - start) * 1000
    except OSError:
        return None


def main() -> None:
    session = requests.Session()
    print("开始抓取 IP 地址…")
    all_ips = collect_ips(session)
    print(f"总共收集到 {len(all_ips)} 个唯一有效 CF IP")
    if not all_ips:
        print("没有抓到 IP，保留旧 ip.txt，不覆盖。")
        return

    print("开始测速（443 端口）…")
    latency: dict[str, float] = {}
    with ThreadPoolExecutor(max_workers=20) as pool:
        futures = {pool.submit(measure_latency, ip): ip for ip in all_ips}
        for fut in as_completed(futures):
            ip = futures[fut]
            ms = fut.result()
            if ms is not None:
                latency[ip] = ms
    print(f"测速通过 {len(latency)}/{len(all_ips)} 个，测不通的已丢弃")
    if not latency:
        print("全部测速失败，保留旧 ip.txt，不覆盖。")
        return

    print("开始查询国家信息…")
    countries = get_countries(sorted(latency), session)

    # 按国家分组，组内按延迟从低到高排
    groups: dict[str, list[tuple[str, float]]] = {}
    for ip, ms in latency.items():
        code, name = countries.get(ip, ("", "未知"))
        groups.setdefault(name, []).append((ip, ms, code))
    for items in groups.values():
        items.sort(key=lambda x: x[1])

    with open("ip.txt", "w", encoding="utf-8") as f:
        for country in sorted(groups):
            for i, (ip, ms, code) in enumerate(groups[country], 1):
                f.write(f"{ip}#{flag(code)} {country}{i}\n")
                print(f"{ip} {country} {ms:.0f}ms")
    print(f"已保存 {len(latency)} 个 IP 到 ip.txt")


if __name__ == "__main__":
    main()
