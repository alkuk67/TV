"""
酒店源抓取模块 — 从速度测试站获取 IPTV 节点并按类型解析
"""
import asyncio
import json
import time
import logging
import aiohttp
import config.config as config
from urllib.parse import urljoin, urlparse, urlunparse

logger = logging.getLogger(__name__)


def _as_timeout(timeout):
    """Accept seconds or ClientTimeout; always return ClientTimeout."""
    if isinstance(timeout, aiohttp.ClientTimeout):
        return timeout
    try:
        return aiohttp.ClientTimeout(total=float(timeout))
    except (TypeError, ValueError):
        return aiohttp.ClientTimeout(total=15)


async def _fetch_json(session, url, timeout):
    """通用 JSON 请求"""
    try:
        async with session.get(url, timeout=_as_timeout(timeout)) as resp:
            resp.raise_for_status()
            text = await resp.text()
            return json.loads(text)
    except Exception:
        return None


async def _fetch_text(session, url, timeout):
    """通用文本请求（自动识别 UTF-8/GBK 编码）"""
    try:
        async with session.get(url, timeout=_as_timeout(timeout)) as resp:
            resp.raise_for_status()
            raw = await resp.read()
            # 优先 UTF-8（大多数 ZHGXTV 接口是 UTF-8）
            try:
                text = raw.decode("utf-8")
                return text
            except UnicodeDecodeError:
                pass
            # GBK 兜底
            return raw.decode("gbk", errors="replace")
    except Exception:
        return None


async def fetch_nodes(session=None):
    """从速度测试站拉取节点列表，按 allowed_orgs 过滤。"""
    hotel_api = config.hotel_config.get("hotel_api")
    if not hotel_api:
        logger.warning("[酒店源] hotel_api 未配置，跳过")
        return []
    allowed_orgs = config.hotel_config.get("allowed_orgs", [])
    timeout = aiohttp.ClientTimeout(total=15)
    if session is not None:
        data = await _fetch_json(session, hotel_api, timeout)
    else:
        verify_ssl = bool(config.hotel_config.get("verify_ssl", True))
        connector = aiohttp.TCPConnector(limit=5, ssl=verify_ssl)
        async with aiohttp.ClientSession(connector=connector, timeout=timeout) as temp_session:
            data = await _fetch_json(temp_session, hotel_api, timeout)
    if not data or "results" not in data:
        logger.warning("[酒店源] 未获取到节点数据")
        return []
    all_nodes = data["results"]
    logger.info(f"[酒店源] 共获取 {len(all_nodes)} 个节点")
    if allowed_orgs:
        filtered = [n for n in all_nodes if n.get("org", "") in allowed_orgs]
        logger.info(f"[酒店源] 按运营商过滤后剩余 {len(filtered)} 个节点")
    else:
        filtered = all_nodes
    type_count = {}
    for n in filtered:
        t = n.get("matchType", "unknown")
        type_count[t] = type_count.get(t, 0) + 1
    logger.info(f"[酒店源] 类型分布: {type_count}")
    return filtered


async def parse_txiptv(session, host, timeout):
    """TXIPTV: 返回 {channel_name: url}"""
    result = {}
    url = f"{host}/iptv/live/1000.json?key=txiptv"
    data = await _fetch_json(session, url, timeout)
    if not data or data.get("code") != 0:
        return result
    for ch in data.get("data", []):
        name = ch.get("name", "").strip()
        path = ch.get("url", "").strip()
        if name and path:
            full_url = path if path.startswith(("http://", "https://")) else urljoin(f"{host.rstrip('/')}/", path)
            result[name] = full_url
    return result


async def parse_zhgxtv(session, host, timeout):
    """ZHGXTV: 返回 {channel_name: url}，过滤乱码行"""
    result = {}
    url = f"{host}/ZHGXTV/Public/json/live_interface.txt"
    text = await _fetch_text(session, url, timeout)
    if not text:
        return result
    for line in text.splitlines():
        line = line.strip()
        if not line or "," not in line:
            continue
        parts = line.split(",", 1)
        if len(parts) != 2:
            continue
        name, channel_url = parts[0].strip(), parts[1].strip()
        if not name or not channel_url:
            continue
        # live_interface.txt returns placeholder IP (e.g. http://2.2.2.2/hls/4/index.m3u8);
        # rewrite to the real host so the URL is playable
        parsed = urlparse(channel_url)
        if parsed.scheme in ("http", "https"):
            host_parsed = urlparse(host)
            if parsed.hostname in (None, "", "2.2.2.2") or parsed.netloc != host_parsed.netloc:
                channel_url = urlunparse((host_parsed.scheme or "http", host_parsed.netloc, parsed.path or "/", parsed.params, parsed.query, parsed.fragment))
            result[name] = channel_url
        elif channel_url.startswith("/"):
            result[name] = urljoin(f"{host.rstrip('/')}/", channel_url)
    return result


# Backwards-compatible alias for the previous typo name
parse_zhgxtrv = parse_zhgxtv


async def parse_jsmpeg(session, host, timeout):
    """JSMPEG: 返回 {channel_name: http_url}"""
    result = {}
    url = f"{host}/streamer/list"
    data = await _fetch_json(session, url, timeout)
    if not data or not isinstance(data, list):
        return result
    for item in data:
        name = item.get("name", "").strip()
        key = item.get("key", "").strip()
        source = item.get("source", "").strip()
        if not name:
            continue
        # streamer/list source is an rtsp:// direct link (not playable);
        # build the hls URL from key whenever present
        if key:
            result[name] = f"{host}/hls/{key}/index.m3u8"
        elif source.startswith("http"):
            result[name] = source
    return result


# hsmdtv panel has no channel-list API; sampled hosts all expose the same
# fixed 40 channels at /newlive/live/hls/<N>/live.m3u8 (N=1..40).
# Names verified identical across 7 hosts from iptvs.pes.im.
HSMDTV_CHANNEL_NAMES = {
    1: "CCTV1", 2: "CCTV2", 3: "CCTV3", 4: "CCTV4", 5: "CCTV5",
    6: "CCTV5+", 7: "CCTV6", 8: "CCTV7", 9: "CCTV8", 10: "CCTV9",
    11: "CCTV10", 12: "CCTV11", 13: "CCTV12", 14: "CCTV13",
    15: "CCTV14", 16: "CCTV15", 17: "CCTV16", 18: "CGTN",
    19: "福建综合", 20: "东南卫视",
    21: "福建乡村振兴", 22: "福建新闻",
    23: "福建电视剧", 24: "福建旅游",
    25: "福建经济生活", 26: "福建少儿",
    27: "海峡卫视", 28: "厦门卫视",
    29: "东方卫视", 30: "湖南卫视",
    31: "江苏卫视", 32: "浙江卫视",
    33: "河北卫视", 34: "广东卫视",
    35: "山东卫视", 36: "湖北卫视",
    37: "深圳卫视", 38: "黑龙江卫视",
    39: "贵州卫视", 40: "安徽卫视",
}


HSMDTV_CANARY_IDS = (1, 21, 40)


async def parse_hsmdtv(session, host, timeout):
    """HSMDTV: no list API; sequentially canary-probe host liveness, then emit the fixed lineup."""
    result = {}
    # Probe sequentially so healthy hosts succeed on the first request (id=1)
    # and dead hosts respect the outer concurrency semaphore without multiplying load 3x.
    alive = False
    for n in HSMDTV_CANARY_IDS:
        if await _probe_hsm_id(session, host, n, timeout) is not None:
            alive = True
            break
    if not alive:
        return result
    for n, name in HSMDTV_CHANNEL_NAMES.items():
        result[name] = f"{host}/newlive/live/hls/{n}/live.m3u8"
    return result


async def _probe_hsm_id(session, host, n, timeout):
    """Probe one hsmdtv id; return n if 200 + #EXTM3U else None."""
    url = f"{host}/newlive/live/hls/{n}/live.m3u8"
    try:
        async with session.get(url, timeout=_as_timeout(timeout)) as resp:
            if resp.status != 200:
                return None
            body = (await resp.read()).decode("utf-8", errors="ignore")
            if "#EXTM3U" in body:
                return n
    except Exception:
        pass
    return None


async def fetch_all_from_hotel():
    """
    主入口：获取所有节点，按类型解析，返回 channels 格式。
    返回: {category: {channel_name: [urls]}}
    """
    timeout = aiohttp.ClientTimeout(total=config.hotel_config.get("timeout", 15), connect=5)
    concurrency = int(config.hotel_config.get("concurrency", 50))
    connector = aiohttp.TCPConnector(limit=concurrency, ssl=False)
    channels = {}
    per_node_timeout = float(config.hotel_config.get("timeout", 15)) + 10
    sem = asyncio.Semaphore(concurrency)
    max_hosts = int(config.hotel_config.get("max_hosts", 0))

    async def _parse_host(mt, host, session):
        if mt == "txiptv":
            return await parse_txiptv(session, host, timeout)
        if mt == "zhgxtv":
            return await parse_zhgxtv(session, host, timeout)
        if mt == "jsmpeg":
            return await parse_jsmpeg(session, host, timeout)
        if mt == "hsmdtv":
            return await parse_hsmdtv(session, host, timeout)
        return {}

    async def _select_best_hosts(all_nodes, session):
        """Probe host latency, prefer 2xx/3xx over 4xx, drop 5xx and unreachable hosts."""
        probe_timeout = aiohttp.ClientTimeout(total=3, connect=2)

        async def _probe(node):
            host = (node.get("link") or "").rstrip("/")
            t0 = time.monotonic()
            try:
                async with sem:
                    async with session.get(f"{host}/", timeout=probe_timeout) as resp:
                        status = resp.status
                if status >= 500:
                    return (None, node)
                tier = 0 if status < 400 else 1
                return ((tier, time.monotonic() - t0), node)
            except Exception:
                return (None, node)

        results = await asyncio.gather(*(_probe(n) for n in all_nodes))
        alive = sorted((r for r in results if r[0] is not None), key=lambda x: x[0])
        selected = [n for _, n in alive[:max_hosts]]
        logger.info(f"[酒店源] 延迟探测 {len(all_nodes)} 个 host，存活 {len(alive)}，取最快 {len(selected)} 个")
        picked = {}
        for n in selected:
            mt = n.get("matchType", "unknown")
            picked.setdefault(mt, []).append(n)
        return picked

    async def _parse_node(mt, node, session):
        host = (node.get("link") or "").rstrip("/")
        if not host.startswith(("http://", "https://")):
            return
        try:
            async with sem:
                result = await asyncio.wait_for(
                    _parse_host(mt, host, session), timeout=per_node_timeout
                )
                for name, url in result.items():
                    channels.setdefault(mt, {}).setdefault(name, []).append(url)
        except Exception as e:
            logger.warning(f"[酒店源] {node.get('link')} 解析异常: {e}")

    async with aiohttp.ClientSession(connector=connector, timeout=timeout) as session:
        nodes = await fetch_nodes(session=session)
        if not nodes:
            return {}

        by_type = {}
        seen_hosts = set()
        for node in nodes:
            mt = node.get("matchType", "unknown")
            host = (node.get("link") or "").rstrip("/")
            if not host.startswith(("http://", "https://")):
                continue
            if (mt, host) in seen_hosts:
                continue
            seen_hosts.add((mt, host))
            by_type.setdefault(mt, []).append(node)

        if max_hosts > 0:
            all_nodes = [node for nl in by_type.values() for node in nl]
            if len(all_nodes) > max_hosts:
                by_type = await _select_best_hosts(all_nodes, session)
        tasks = [_parse_node(mt, node, session) for mt, nl in by_type.items() for node in nl]
        await asyncio.gather(*tasks, return_exceptions=True)

    # 去重
    for cat in channels:
        for name in channels[cat]:
            channels[cat][name] = list(dict.fromkeys(channels[cat][name]))

    total = sum(len(urls) for ch in channels.values() for urls in ch.values())
    logger.info(f"[酒店源] 解析完成，共 {total} 个频道-URL 组合")
    return channels
