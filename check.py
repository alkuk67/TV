"""
IPTV 质量检测模块
双引擎：HTTP 快筛 + FFprobe 中度探测
"""
import asyncio
import ipaddress
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
from urllib.parse import urljoin, urlparse
import aiohttp
import config.config as config

_stop_flag = False
# 跨进程停止标志文件：web/server.py 写入，main.py/check.py 轮询，
# 使外部启动或子进程方式运行的 main.py 也能收到停止信号
STOP_FLAG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "stop.flag")
DEAD_HOSTS_CACHE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cache", "dead_hosts.json")


def set_stop_flag(value):
    global _stop_flag
    _stop_flag = value


def check_stop_flag():
    if _stop_flag:
        return True
    try:
        return os.path.exists(STOP_FLAG_FILE)
    except OSError:
        return False

logger = logging.getLogger(__name__)



def clear_stop_signal():
    global _stop_flag
    _stop_flag = False
    try:
        if os.path.exists(STOP_FLAG_FILE):
            os.remove(STOP_FLAG_FILE)
    except OSError:
        pass


def request_stop_via_signal():
    global _stop_flag
    _stop_flag = True
    try:
        with open(STOP_FLAG_FILE, "w", encoding="utf-8") as f:
            f.write("stop")
    except OSError:
        pass

def _strip_suffix(url: str) -> str:
    """去掉 $LR... 等播放器自定义后缀"""
    if "$" in url:
        return url.split("$", 1)[0]
    return url


def _get_domain(url: str) -> str:
    """从 URL 中提取 scheme://host[:port]（正确保留 IPv6 端口）。"""
    if not url:
        return ""
    stripped = _strip_suffix(url)
    parsed = urlparse(stripped)
    if parsed.scheme in ("http", "https") and parsed.netloc:
        return f"{parsed.scheme}://{parsed.netloc}"
    return ""


def _is_blacklisted(url: str) -> bool:
    blacklist = getattr(config, "url_blacklist", None) or ()
    return any(entry and entry in url for entry in blacklist)


def _is_private_or_reserved_url(url: str) -> bool:
    """识别 URL 中的内网/回环/链路本地/保留 IP 字面量。"""
    hostname = urlparse(_strip_suffix(url)).hostname
    if not hostname:
        return False
    try:
        ip = ipaddress.ip_address(hostname)
    except ValueError:
        return False
    return ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_unspecified


def _load_dead_hosts(ttl_hours: float, cache_file: str = None) -> dict:
    cache_file = cache_file or DEAD_HOSTS_CACHE_FILE
    if ttl_hours <= 0 or not os.path.isfile(cache_file):
        return {}
    now = time.time()
    ttl_sec = ttl_hours * 3600
    try:
        with open(cache_file, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            return {}
        return {
            host: meta for host, meta in raw.items()
            if isinstance(meta, dict) and now - float(meta.get("ts", 0)) < ttl_sec
        }
    except Exception:
        return {}


def _save_dead_hosts(dead_hosts: dict, cache_file: str = None):
    cache_file = cache_file or DEAD_HOSTS_CACHE_FILE
    parent = os.path.dirname(os.path.abspath(cache_file))
    os.makedirs(parent, exist_ok=True)
    tmp_path = None
    try:
        fd, tmp_path = tempfile.mkstemp(dir=parent, prefix=".dead_hosts.")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(dead_hosts, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, cache_file)
        tmp_path = None
    except Exception as e:
        logger.debug(f"[质量检测] 保存死主机缓存失败: {e}")
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def _is_m3u8_url(url: str) -> bool:
    """判断是否为 m3u8 地址"""
    lower = _strip_suffix(url).lower()
    return ".m3u8" in lower or "index.m3u8" in lower


def _get_base_url(url: str) -> str:
    """获取 URL 的基地址（用于拼接相对路径的 TS 片段）"""
    stripped = _strip_suffix(url)
    idx = stripped.rfind("/")
    return stripped[:idx + 1] if idx != -1 else stripped


async def _http_fast_check(session, url, timeout):
    result = {'url': url, 'status': 'unknown', 'detail': '', 'layer': 'fast'}
    req_start = time.monotonic()
    connect_timeout = min(float(timeout), 2.5)
    try:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=timeout, connect=connect_timeout)) as resp:
            if resp.status != 200:
                result['status'] = 'failed'
                result['detail'] = f'http_status={resp.status}'
                result['response_time_ms'] = int((time.monotonic() - req_start) * 1000)
                return result
            content_type = (resp.headers.get('Content-Type') or '').lower()
            # 限量读取响应体（64KB）：直播 TS 流是无限流，读完整 body 必然
            # 撞上总超时而被误判为 timeout 失效
            data = bytearray()
            while len(data) < 65536:
                chunk = await resp.content.read(65536 - len(data))
                if not chunk:
                    break
                data.extend(chunk)
            if len(data) < 10:
                result['status'] = 'empty'
                result['detail'] = 'playlist is empty'
                result['response_time_ms'] = int((time.monotonic() - req_start) * 1000)
                return result
            is_hls = _is_m3u8_url(url) or 'mpegurl' in content_type
            if is_hls:
                text = bytes(data).decode('utf-8', errors='replace')
                if '#EXTM3U' not in text:
                    result['status'] = 'failed'
                    result['detail'] = 'invalid m3u8 (missing #EXTM3U)'
                    result['response_time_ms'] = int((time.monotonic() - req_start) * 1000)
                    return result
                ts_lines = [l.strip() for l in text.splitlines()
                            if l.strip() and not l.strip().startswith('#')]
                result['ts_count'] = len(ts_lines)
                if not ts_lines:
                    result['status'] = 'ok_no_ts'
                    result['detail'] = 'live m3u8 (no ENDLIST)'
                else:
                    result['status'] = 'ok'
                    result['detail'] = f'playlist_ok ts_entries={len(ts_lines)}'
            else:
                result['status'] = 'ok'
                result['detail'] = 'http_ok'
            result['response_time_ms'] = int((time.monotonic() - req_start) * 1000)
    except asyncio.TimeoutError:
        result['status'] = 'timeout'
        result['failure_kind'] = 'timeout'
        result['detail'] = f'timeout >{timeout}s'
        result['response_time_ms'] = 9999
    except aiohttp.ClientConnectorError as e:
        result['status'] = 'error'
        result['failure_kind'] = 'connect_error'
        result['detail'] = str(e)
        result['response_time_ms'] = 9999
    except Exception as e:
        result['status'] = 'error'
        result['detail'] = str(e)
        result['response_time_ms'] = 9999
    return result

async def _http_byte_check(session, url, timeout, min_bytes=100000):
    """For rtp/udp proxy URLs: download and check byte count.
    Downloads until min_bytes reached or timeout, then decides ok/failed."""
    import time
    result = {"url": url, "status": "unknown", "detail": "", "layer": "fast", "bytes": 0}
    req_start = time.time()
    try:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=timeout)) as resp:
            if resp.status != 200:
                result["status"] = "failed"
                result["detail"] = f"http_status={resp.status}"
                return result
            total_bytes = 0
            # Keep reading until we have enough bytes or timeout
            while total_bytes < min_bytes:
                remaining = timeout - (time.time() - req_start)
                if remaining <= 0:
                    break
                try:
                    data = await resp.content.read(min(65536, min_bytes - total_bytes + 1024))
                    if not data:
                        break
                    total_bytes += len(data)
                except Exception:
                    break
            result["bytes"] = total_bytes
            elapsed = time.time() - req_start
            if total_bytes >= min_bytes:
                result["status"] = "ok"
                kbps = total_bytes * 8 / elapsed / 1000 if elapsed > 0 else 0
                result["detail"] = f"bytes={total_bytes} kbps={kbps:.0f}"
            else:
                result["status"] = "failed"
                result["detail"] = f"bytes={total_bytes} < {min_bytes}"
            result["response_time_ms"] = int(elapsed * 1000)
    except asyncio.TimeoutError:
        result["status"] = "timeout"
        result["detail"] = f"timeout >{timeout}s"
        result["response_time_ms"] = 9999
    except Exception as e:
        result["status"] = "error"
        result["detail"] = str(e)[:60]
        result["response_time_ms"] = 9999
    return result

def _extract_m3u8_media_urls(m3u8_url: str, m3u8_content: str, limit: int = 5):
    """解析 m3u8，返回 (segment_urls, variant_playlist_url)。"""
    lines = [l.strip() for l in m3u8_content.splitlines() if l.strip()]
    # Master playlist: follow the first variant playlist
    for i, line in enumerate(lines):
        if line.startswith("#EXT-X-STREAM-INF"):
            for nxt in lines[i + 1:]:
                if not nxt.startswith("#"):
                    return [], urljoin(m3u8_url, nxt)
    seg_urls = []
    for line in lines:
        if line.startswith("#"):
            continue
        full_url = urljoin(m3u8_url, line)
        seg_urls.append(full_url)
        if len(seg_urls) >= limit:
            break
    return seg_urls, None


async def _m3u8_speed_test(url, timeout, session=None):
    """异步深度探测 m3u8 直播流：复用 aiohttp 会话，支持相对/带参数分片与 master playlist。"""
    timeout = max(float(timeout), 0.001)
    deadline = time.monotonic() + timeout
    result = {
        "status": "ok",
        "detail": "",
        "target_duration": 0,
        "segment_count": 0,
        "is_live": False,
        "quality_score": 0,
        "speed_kbps": 0,
        "bandwidth_score": 0,
        "stream_quality": {"first_frame_delay_ms": 0, "jitter_ms": 0, "packet_loss": 0.0},
    }

    owns_session = session is None
    if owns_session:
        session = aiohttp.ClientSession(connector=aiohttp.TCPConnector(limit=4, ssl=False))

    try:
        async def _fetch_text_capped(target_url, max_bytes=256 * 1024):
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise asyncio.TimeoutError
            async with session.get(target_url, timeout=aiohttp.ClientTimeout(total=rem)) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"http_status={resp.status}")
                buf = bytearray()
                while len(buf) < max_bytes:
                    chunk = await resp.content.read(min(65536, max_bytes - len(buf)))
                    if not chunk:
                        break
                    buf.extend(chunk)
                return bytes(buf).decode("utf-8", errors="replace"), len(buf)

        # 下载 m3u8 playlist（若为 master playlist，最多跟进一层 variant）
        m3u8_start = time.monotonic()
        playlist_url = url
        m3u8_content = ""
        playlist_bytes = 0
        try:
            for _depth in range(2):
                m3u8_content, nbytes = await _fetch_text_capped(playlist_url)
                playlist_bytes += nbytes
                if "#EXTM3U" not in m3u8_content:
                    raise RuntimeError("missing #EXTM3U")
                ts_urls, variant_url = _extract_m3u8_media_urls(playlist_url, m3u8_content, limit=5)
                if variant_url and not ts_urls:
                    playlist_url = variant_url
                    continue
                break
            else:
                ts_urls = []
            m3u8_elapsed = time.monotonic() - m3u8_start
        except Exception:
            result["status"] = "failed"
            result["detail"] += " m3u8_fail"
            result["speed_kbps"] = 0
            return result

        # Detect SCTE-35 ad insertion markers in m3u8 playlist
        ad_markers = sum(1 for line in m3u8_content.splitlines()
            if any(marker in line for marker in ("SCTE35", "CUE-OUT", "CUE-IN", "DATERANGE")))
        result["ad_detected"] = ad_markers > 0
        result["ad_marker_count"] = ad_markers
        if ad_markers:
            result["detail"] += f" ad_markers={ad_markers}"

        if not ts_urls:
            result["status"] = "failed"
            result["detail"] += " no_ts"
            result["speed_kbps"] = 0
            return result

        # 下载前 3 个 TS 分片，综合计算速度（单分片限 2MB 防超大/无限流）
        total_bytes = playlist_bytes
        total_time = m3u8_elapsed
        ts_downloaded = 0
        seg_ms = []
        max_seg_bytes = int(getattr(config, "speed_test_max_bytes", 512 * 1024)) * 4

        for ts_url in ts_urls[:3]:
            rem = deadline - time.monotonic()
            if rem <= 0:
                break
            try:
                ts_start = time.monotonic()
                seg_bytes = 0
                async with session.get(ts_url, timeout=aiohttp.ClientTimeout(total=rem)) as ts_resp:
                    if ts_resp.status != 200:
                        continue
                    while seg_bytes < max_seg_bytes and time.monotonic() < deadline:
                        chunk = await ts_resp.content.read(65536)
                        if not chunk:
                            break
                        seg_bytes += len(chunk)
                ts_elapsed = time.monotonic() - ts_start
                if seg_bytes > 0:
                    total_bytes += seg_bytes
                    total_time += ts_elapsed
                    ts_downloaded += 1
                    seg_ms.append(ts_elapsed * 1000)
            except Exception:
                continue

        # 计算综合速度（统一使用标准 kbps = 1000 bps）
        if ts_downloaded == 0:
            result["status"] = "failed"
            result["detail"] += " all_ts_fail"
            result["speed_kbps"] = 0
        elif total_time > 0:
            speed_kbps = total_bytes * 8 / total_time / 1000
            result["speed_kbps"] = int(speed_kbps)
            result["detail"] += f" {ts_downloaded}ts_avg"
        else:
            result["speed_kbps"] = 0

        speed = result["speed_kbps"]
        if speed >= 3000:
            result["bandwidth_score"] = 90
        elif speed >= 2000:
            result["bandwidth_score"] = 70
        elif speed >= 1000:
            result["bandwidth_score"] = 50
        else:
            result["bandwidth_score"] = 30

        result["stream_quality"] = {
            "first_frame_delay_ms": int(m3u8_elapsed * 1000),
            "jitter_ms": 0,
            "packet_loss": 0.0,
        }
        if len(seg_ms) >= 2:
            mean = sum(seg_ms) / len(seg_ms)
            variance = sum((x - mean) ** 2 for x in seg_ms) / len(seg_ms)
            result["stream_quality"]["jitter_ms"] = int(variance ** 0.5)

        if result["speed_kbps"] > 0:
            result["detail"] += f" speed={result['speed_kbps']}kbps"
        else:
            result["detail"] += " speed=unknown"

        return result
    finally:
        if owns_session:
            await session.close()


async def _download_speed_test(session, url, timeout):
    """非 m3u8 流（/udp/、/rtp/ 等 HTTP 代理流）的测速：边下边统计字节数。"""
    import time
    result = {
        "status": "skip",
        "detail": "",
        "speed_kbps": 0,
        "stream_quality": {"first_frame_delay_ms": 0, "jitter_ms": 0, "packet_loss": 0.0},
    }
    req_start = time.time()
    total_bytes = 0
    first_chunk_ms = 0
    chunk_intervals = []
    last_read_at = None
    try:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=timeout)) as resp:
            if resp.status != 200:
                result["detail"] = f"http_status={resp.status}"
                return result
            chunk_size = 65536
            max_bytes = getattr(config, "speed_test_max_bytes", 512 * 1024)
            while total_bytes < max_bytes and time.time() - req_start < timeout:
                read_start = time.time()
                data = await resp.content.read(chunk_size)
                if not data:
                    break
                read_at = time.time()
                if total_bytes == 0:
                    first_chunk_ms = int((read_start - req_start) * 1000)
                if last_read_at is not None:
                    chunk_intervals.append((read_at - last_read_at) * 1000)
                last_read_at = read_at
                total_bytes += len(data)
        elapsed = time.time() - req_start
        if total_bytes and elapsed > 0:
            result["speed_kbps"] = int(total_bytes * 8 / elapsed / 1000)
            result["status"] = "ok"
            result["detail"] = f"download={total_bytes}B {result['speed_kbps']}kbps"
            result["stream_quality"]["first_frame_delay_ms"] = first_chunk_ms
            if len(chunk_intervals) >= 2:
                mean = sum(chunk_intervals) / len(chunk_intervals)
                variance = sum((x - mean) ** 2 for x in chunk_intervals) / len(chunk_intervals)
                result["stream_quality"]["jitter_ms"] = int(variance ** 0.5)
        else:
            result["detail"] = "no_data"
    except asyncio.TimeoutError:
        if total_bytes:
            elapsed = time.time() - req_start
            result["speed_kbps"] = int(total_bytes * 8 / elapsed / 1000)
            result["status"] = "ok"
            result["detail"] = f"download={total_bytes}B {result['speed_kbps']}kbps"
            result["stream_quality"]["first_frame_delay_ms"] = first_chunk_ms
            if len(chunk_intervals) >= 2:
                mean = sum(chunk_intervals) / len(chunk_intervals)
                variance = sum((x - mean) ** 2 for x in chunk_intervals) / len(chunk_intervals)
                result["stream_quality"]["jitter_ms"] = int(variance ** 0.5)
        else:
            result["status"] = "timeout"
            result["detail"] = f"timeout >{timeout}s"
    except Exception as e:
        result["detail"] = str(e)[:60]

    # Streaming continuity analysis: detect bursty data delivery
    bursty_gap = getattr(config, "bursty_max_gap_ms", 0)
    if bursty_gap > 0 and result["status"] == "ok" and len(chunk_intervals) >= 3:
        avg_interval = sum(chunk_intervals) / len(chunk_intervals)
        max_interval = max(chunk_intervals)
        ratio = getattr(config, "bursty_ratio", 4.0)
        if max_interval > avg_interval * ratio and max_interval > bursty_gap:
            result["status"] = "ok_unstable"
            result["detail"] += f" bursty(max_gap={int(max_interval)}ms)"

    return result

async def _unified_probe(session, clean_url, ffprobe_timeout, ffprobe_semaphore=None, ffprobe_available=None):
    """统一探测接口：一次 ffprobe 调用获取全部元数据 + m3u8/HTTP 速度测试"""
    if ffprobe_available is None:
        ffprobe_available = bool(config.enable_ffprobe) and _is_ffprobe_available()
    if not ffprobe_available:
        return {"status": "ok", "detail": "ffprobe unavailable/disabled", "layer": "fast"}
    # 1. ffprobe 获取流元数据和格式信息（通过独立信号量限制进程并发）
    if ffprobe_semaphore is not None:
        async with ffprobe_semaphore:
            if check_stop_flag():
                return {"status": "stopped", "detail": "stop requested", "layer": "fast"}
            probe = await _ffprobe_thread_async(clean_url, ffprobe_timeout, config.ffprobe_max_streams)
    else:
        probe = await _ffprobe_thread_async(clean_url, ffprobe_timeout, config.ffprobe_max_streams)
    if probe["status"] != "ok":
        return {"status": probe["status"], "detail": probe["detail"], "layer": "ffprobe_fail"}

    result = {
        "status": "ok",
        "detail": probe["detail"],
        "layer": "ffprobe",
        "response_time_ms": probe.get("response_time_ms", 0),
        "ffprobe": probe,
    }

    # 若 ffprobe 采样阶段已读取足够字节并测出吞吐速度，直接复用结果避免二次下载
    skip_redundant = bool(getattr(config, "skip_redundant_speed_test", True))
    sampled_speed = probe.get("measured_speed_kbps", 0)
    sampled_bytes = probe.get("sampled_bytes", 0)
    if skip_redundant and sampled_speed > 0 and sampled_bytes >= 65536:
        deep = {
            "status": "ok",
            "detail": f"ffprobe_sample={sampled_bytes}B speed={sampled_speed}kbps",
            "speed_kbps": sampled_speed,
            "target_duration": int(probe.get("target_duration", 0) or 0),
            "duration": float(probe.get("duration", 0) or 0),
            "is_live": "hls" in (probe.get("format_name") or "") or "mpegts" in (probe.get("format_name") or ""),
            "stream_quality": {
                "first_frame_delay_ms": probe.get("response_time_ms", 0),
                "jitter_ms": 0,
                "packet_loss": 0.0,
            },
        }
        result["layer"] = "deep"
        result["deep"] = deep
        result["stream_quality"] = deep["stream_quality"]
        result["speed_kbps"] = sampled_speed
        return result

    # 2. 如果是 m3u8，复用 aiohttp 会话进行异步速度测试
    if _is_m3u8_url(clean_url):
        deep = await _m3u8_speed_test(clean_url, config.deep_probe_timeout, session=session)
        # 合并 ffprobe 的格式信息到 deep 字典
        fmt_name = probe.get("format_name", "")
        fmt_target_dur = probe.get("target_duration", 0)
        fmt_duration = probe.get("duration", 0)
        if not deep.get("target_duration") and fmt_target_dur:
            deep["target_duration"] = int(fmt_target_dur)
        if not deep.get("duration") and fmt_duration:
            deep["duration"] = fmt_duration
        if not deep.get("is_live") and fmt_name and ("hls" in fmt_name or "mpegts" in fmt_name):
            deep["is_live"] = True
        if deep["target_duration"] > 0 and deep.get("duration", 0) > 0 and not deep.get("segment_count"):
            deep["segment_count"] = int(deep["duration"] / deep["target_duration"])
        if deep["target_duration"] > 0 and not deep.get("quality_score"):
            td = deep["target_duration"]
            deep["quality_score"] = 80 if 2 <= td <= 10 else (60 if td < 2 else 50)
        if deep.get("segment_count", 0) > 0:
            deep["detail"] = f"hls segments~{deep['segment_count']} target_dur={deep['target_duration']}s"

        if deep.get("status") == "ok":
            result["layer"] = "deep"
            result["deep"] = deep
            if deep.get("stream_quality"):
                result["stream_quality"] = deep["stream_quality"]
            result["speed_kbps"] = deep.get("speed_kbps", 0)
    else:
        # 非 m3u8 流（/udp/、/rtp/ 代理流、普通 HTTP 流）用原来的下载测速方案
        deep = await _download_speed_test(
            session, clean_url, getattr(config, "speed_test_timeout", 5)
        )
        if deep.get("status") in ("ok", "ok_unstable"):
            result["layer"] = "deep"
            result["deep"] = deep
            if deep.get("stream_quality"):
                result["stream_quality"] = deep["stream_quality"]
            result["speed_kbps"] = deep.get("speed_kbps", 0)

    return result

async def _ffprobe_thread_async(url, timeout, max_streams):
    """用线程池异步运行 ffprobe（避开 Windows ProcessPoolExecutor 问题）"""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, _run_ffprobe, url, timeout, max_streams)



def _find_ffprobe():
    """查找 ffprobe 可执行文件"""
    if config.ffprobe_path:
        return config.ffprobe_path
    path = shutil.which("ffprobe")
    return path or "ffprobe"


def _is_ffprobe_available() -> bool:
    if config.ffprobe_path:
        return os.path.isfile(config.ffprobe_path) and os.access(config.ffprobe_path, os.X_OK)
    return shutil.which("ffprobe") is not None


def _ffprobe_env():
    """构建 ffprobe 环境变量：默认直连（与 aiohttp 一致），避免国内直播源被本地代理拖慢 5 倍以上。"""
    if getattr(config, "ffprobe_use_proxy", False):
        return None
    env = os.environ.copy()
    for key in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        env.pop(key, None)
    return env


def _run_ffprobe(url, timeout, max_streams):
    """运行 ffprobe 探流，返回元数据字典（一次调用同时获取流和格式信息）"""
    ffprobe = _find_ffprobe()
    sample_sec = getattr(config, "bitrate_sample_sec", 0)
    cmd = [
        ffprobe,
        "-v", "quiet",
        "-threads", "1",
        "-probesize", "1M",
        "-analyzeduration", "1500000",
        "-print_format", "json",
        "-show_streams",
        "-show_format",
    ]
    if sample_sec > 0:
        cmd += ["-show_entries", "packet=stream_index,size,pts_time", "-read_intervals", f"%+{sample_sec}"]
    cmd += ["-rw_timeout", str(int(timeout * 1000000)), "-i", url]
    probe_start = time.monotonic()
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=False,
            timeout=timeout + 2,
            env=_ffprobe_env(),
        )
        probe_elapsed = max(time.monotonic() - probe_start, 0.001)
        if proc.returncode != 0:
            return {"status": "failed", "detail": f"ffprobe exit={proc.returncode}"}
        data = json.loads(proc.stdout.decode("utf-8", errors="replace"))
        streams = data.get("streams", [])
        try:
            stream_limit = int(max_streams)
        except (TypeError, ValueError):
            stream_limit = 0
        if stream_limit > 0:
            streams = streams[:stream_limit]
        video_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
        audio_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
        fmt = data.get("format", {})

        all_pkts = data.get("packets", [])
        sampled_bytes = sum(int(p.get("size", 0) or 0) for p in all_pkts) if all_pkts else 0
        measured_speed_kbps = int(sampled_bytes * 8 / probe_elapsed / 1000) if sampled_bytes > 0 else 0

        result = {
            "status": "ok",
            "detail": "",
            "video_codec": video_stream.get("codec_name", "") if video_stream else "",
            "width": video_stream.get("width", 0) if video_stream else 0,
            "height": video_stream.get("height", 0) if video_stream else 0,
            "bitrate": 0,
            "format_name": fmt.get("format_name", ""),
            "target_duration": int(fmt.get("target_duration", 0)) if fmt.get("target_duration") else 0,
            "duration": float(fmt.get("duration", 0)) if fmt.get("duration") else 0,
            "response_time_ms": int(probe_elapsed * 1000),
            "sampled_bytes": sampled_bytes,
            "measured_speed_kbps": measured_speed_kbps,
        }
        if video_stream and video_stream.get("bit_rate"):
            result["bitrate"] = int(video_stream["bit_rate"])
        # Do NOT fall back to audio bitrate: audio (128-256kbps) is a different
        # scale from video (2-8Mbps). Let packet sampling calculate the real value.
        # packet 采样计算真实码率（TS 无 bit_rate 字段时 fallback）
        if result["bitrate"] == 0 and sample_sec > 0:
            pkts = all_pkts
            video_index = video_stream.get("index") if video_stream else None
            if video_index is not None:
                pkts = [p for p in pkts if p.get("stream_index") == video_index]
            if len(pkts) >= 2:
                total_bytes = sum(int(p.get("size", 0) or 0) for p in pkts)
                try:
                    pts_vals = [float(p["pts_time"]) for p in pkts if p.get("pts_time") is not None]
                    if len(pts_vals) >= 2:
                        duration = max(pts_vals) - min(pts_vals)
                        if duration > 0:
                            result["bitrate"] = int(total_bytes * 8 / duration)
                except (ValueError, TypeError):
                    pass
        detail_parts = []
        if video_stream:
            res = f"{result['width']}x{result['height']}"
            detail_parts.append(f"v:{video_stream['codec_name']}@{res}")
        if audio_stream:
            detail_parts.append(f"a:{audio_stream['codec_name']}")
        if result["bitrate"] > 0:
            detail_parts.append(f"br:{result['bitrate']//1000}kbps")
        result["detail"] = " ".join(detail_parts)

        # 格式信息计算 quality_score / segment_count / is_live
        target_dur = result["target_duration"]
        if target_dur > 0 and fmt.get("format_name") and ("hls" in fmt["format_name"] or "mpegts" in fmt["format_name"]):
            result["is_live"] = True
            if result["duration"] > 0:
                result["segment_count"] = int(result["duration"] / target_dur)
            if 2 <= target_dur <= 10:
                result["quality_score"] = 80
            elif target_dur < 2:
                result["quality_score"] = 60
            else:
                result["quality_score"] = 50
            if result.get("segment_count", 0) > 0:
                result["detail"] = f"hls segments~{result['segment_count']} target_dur={target_dur}s"

        return result
    except subprocess.TimeoutExpired:
        return {"status": "timeout", "detail": f"ffprobe timeout >{timeout}s"}
    except Exception as e:
        return {"status": "error", "detail": str(e)}


async def _check_single(session, url, http_timeout, ffprobe_timeout, ffprobe_semaphore=None, ffprobe_available=None):
    """统一检测：HTTP 快筛 + 一次 ffprobe 拿全部信息"""
    clean_url = _strip_suffix(url)
    fast = await _http_fast_check(session, clean_url, http_timeout)
    if fast["status"] not in ("ok", "ok_no_ts"):
        return fast
    # 统一探测：一次 ffprobe + 异步速度测试
    probe = await _unified_probe(
        session, clean_url, ffprobe_timeout,
        ffprobe_semaphore=ffprobe_semaphore,
        ffprobe_available=ffprobe_available,
    )
    if probe["status"] != "ok":
        fast.update(probe)
        return fast
    fast["ffprobe"] = probe["ffprobe"]
    fast["layer"] = probe["layer"]
    if "deep" in probe:
        fast["deep"] = probe["deep"]
    if "stream_quality" in probe:
        fast["stream_quality"] = probe["stream_quality"]
    if "speed_kbps" in probe:
        fast["speed_kbps"] = probe["speed_kbps"]
    return fast



async def _isp_filter_urls(channels):
    """
    ISP 运营商预过滤：在检测前剔除不符合 allowed_isps 的 URL。
    策略：IP 直连优先，域名才 DNS 解析。
    """
    import asyncio
    import ipaddress
    import socket
    from urllib.parse import urlparse
    from isp_checker import get_isp_checker

    allowed = getattr(config, "allowed_isps", [])
    if not allowed:
        return channels, 0

    checker = get_isp_checker()

    # 第一阶段：收集所有唯一 hostname
    host_to_urls: dict[str, set[str]] = {}
    for cat, ch_dict in channels.items():
        for ch_name, url_list in ch_dict.items():
            for url in url_list:
                clean = _strip_suffix(url)
                parsed = urlparse(clean)
                hostname = parsed.hostname or parsed.netloc.split("@")[-1].split(":")[0]
                if hostname:
                    host_to_urls.setdefault(hostname, set()).add(clean)

    # 第二阶段：获取 IP 地址（IP 直连优先，域名才 DNS 解析）
    ip_map: dict[str, str | None] = {}
    hostnames_to_resolve = []
    for hostname in host_to_urls:
        try:
            ipaddress.ip_address(hostname)
            ip_map[hostname] = hostname
        except ValueError:
            hostnames_to_resolve.append(hostname)

    if hostnames_to_resolve:
        ipv6_first = config.ip_version_priority == "ipv6"
        dns_sem = asyncio.Semaphore(20)

        async def _resolve_one(hostname: str) -> list:
            async with dns_sem:
                try:
                    addr_info = await asyncio.get_running_loop().run_in_executor(
                        None, socket.getaddrinfo, hostname, None, socket.AF_UNSPEC, socket.SOCK_STREAM
                    )
                    ips = [info[4][0] for info in addr_info]
                    v4 = [ip for ip in ips if ipaddress.ip_address(ip).version == 4]
                    v6 = [ip for ip in ips if ipaddress.ip_address(ip).version == 6]
                    ordered = (v6 + v4) if ipv6_first else (v4 + v6)
                    return ordered
                except Exception:
                    return []

        tasks = [_resolve_one(h) for h in hostnames_to_resolve]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for hostname, result in zip(hostnames_to_resolve, results):
            if isinstance(result, Exception):
                ip_map[hostname] = []
            else:
                ip_map[hostname] = result  # list of IPs


    # 第三阶段：批量 ISP 过滤（支持多 IP，任一匹配即保留）
    filtered_channels = {}
    removed = 0
    for cat, ch_dict in channels.items():
        filtered_ch = {}
        for ch_name, url_list in ch_dict.items():
            valid_urls = []
            for url in url_list:
                clean = _strip_suffix(url)
                parsed = urlparse(clean)
                hostname = parsed.hostname or parsed.netloc.split("@")[-1].split(":")[0]
                ip_list = ip_map.get(hostname) if hostname else None
                if ip_list:
                    if isinstance(ip_list, str):
                        ip_list = [ip_list]
                    # Keep URL only if at least one resolved IP is from an allowed ISP
                    if not any(checker.is_allowed(ip, allowed) for ip in ip_list):
                        removed += 1
                        continue
                valid_urls.append(url)
            if valid_urls:
                filtered_ch[ch_name] = valid_urls
        if filtered_ch:
            filtered_channels[cat] = filtered_ch

    if removed > 0:
        logger.info(f"[ISP] 预过滤移除 {removed} 个 URL，allowed={allowed}")
    return filtered_channels, removed


async def check_all(channels):
    """
    双引擎并发检测所有频道的所有 URL。
    优化：
      1) 检测前跳过 url_blacklist 命中的 URL
      2) 按 clean_url 全局去重，每条唯一 URL 仅探测一次
      3) HTTP 快筛与 FFprobe 使用独立并发度控制
      4) Host 级连续超时/连接失败熔断，避免对死主机反复超时

    参数:
        channels: {category: {channel_name: [url1, url2, ...]}}

    返回:
        (check_results, fail_domains)
    """
    ffprobe_max_conn = max(1, int(getattr(config, "ffprobe_max_conn", config.check_max_conn)))
    http_max_conn = max(ffprobe_max_conn, int(getattr(config, "http_max_conn", max(config.check_max_conn * 4, 40))))
    host_fail_threshold = int(getattr(config, "host_fail_threshold", 3))
    skip_private_ips = bool(getattr(config, "skip_private_ips", True))
    dead_host_ttl_hours = float(getattr(config, "dead_host_ttl_hours", 6))
    ffprobe_available = bool(config.enable_ffprobe) and _is_ffprobe_available()
    if config.enable_ffprobe and not ffprobe_available:
        logger.warning("[质量检测] 未检测到 ffprobe 可执行文件，本次自动降级为仅 HTTP 快筛模式（避免全部误判为 error）")

    http_semaphore = asyncio.Semaphore(http_max_conn)
    ffprobe_semaphore = asyncio.Semaphore(ffprobe_max_conn)
    dead_hosts_cache = _load_dead_hosts(dead_host_ttl_hours)

    # 1. 收集并按 clean_url 全局去重，同时预过滤黑名单、私网 IP、缓存死主机
    url_refs = {}  # clean_url -> list[(cat, ch_name, original_url)]
    raw_url_count = 0
    blacklisted_skipped = 0
    private_skipped = 0
    dead_cached_skipped = 0
    results = {}
    for cat, ch_dict in channels.items():
        for ch_name, url_list in ch_dict.items():
            for url in url_list:
                raw_url_count += 1
                clean_url = _strip_suffix(url)
                if _is_blacklisted(clean_url):
                    blacklisted_skipped += 1
                    results.setdefault(cat, {}).setdefault(ch_name, {})[url] = {
                        "url": clean_url,
                        "status": "blacklisted",
                        "detail": "matched url_blacklist",
                        "layer": "blacklist",
                    }
                    continue
                if skip_private_ips and _is_private_or_reserved_url(clean_url):
                    private_skipped += 1
                    results.setdefault(cat, {}).setdefault(ch_name, {})[url] = {
                        "url": clean_url,
                        "status": "private_ip",
                        "detail": "skipped private/reserved IP",
                        "layer": "blacklist",
                    }
                    continue
                domain = _get_domain(clean_url)
                if dead_host_ttl_hours > 0 and domain and domain in dead_hosts_cache:
                    dead_cached_skipped += 1
                    results.setdefault(cat, {}).setdefault(ch_name, {})[url] = {
                        "url": clean_url,
                        "status": "dead_cached",
                        "detail": f"cached dead host ({domain})",
                        "layer": "fast",
                        "response_time_ms": 9999,
                    }
                    continue
                url_refs.setdefault(clean_url, []).append((cat, ch_name, url))

    unique_urls = list(url_refs.keys())
    dedup_saved = raw_url_count - blacklisted_skipped - private_skipped - dead_cached_skipped - len(unique_urls)

    # 2. Host 级并发限制与熔断状态（避免同时打爆单台服务器，并让死主机更快熔断）
    per_host_max_conn = max(1, int(getattr(config, "per_host_max_conn", 4)))
    host_sems = {}
    host_consecutive_fails = {}
    host_circuit_open = set()
    circuit_skipped = 0
    completed = 0
    total = len(unique_urls)

    def _skip_circuit_result(clean_url, domain):
        nonlocal completed, circuit_skipped
        circuit_skipped += 1
        completed += 1
        if completed % 100 == 0 or completed == total:
            logger.info(f"[质量检测] 进度: {completed}/{total} ({completed*100//total}%)")
        return (clean_url, {
            "url": clean_url,
            "status": "circuit_open",
            "detail": f"host circuit open ({domain})",
            "layer": "fast",
            "response_time_ms": 9999,
        })

    async def _worker(clean_url):
        nonlocal completed
        domain = _get_domain(clean_url)
        host_sem = host_sems.setdefault(domain, asyncio.Semaphore(per_host_max_conn)) if domain else None

        async def _run_with_http_sem():
            nonlocal completed
            async with http_semaphore:
                if check_stop_flag():
                    return None
                if host_fail_threshold > 0 and domain and domain in host_circuit_open:
                    return _skip_circuit_result(clean_url, domain)
                r = await _check_single(
                    session, clean_url, config.check_timeout, config.ffprobe_timeout,
                    ffprobe_semaphore=ffprobe_semaphore,
                    ffprobe_available=ffprobe_available,
                )
                if host_fail_threshold > 0 and domain:
                    if r.get("status") in ("ok", "ok_no_ts"):
                        host_consecutive_fails[domain] = 0
                        host_circuit_open.discard(domain)
                    elif r.get("failure_kind") in ("timeout", "connect_error"):
                        cnt = host_consecutive_fails.get(domain, 0) + 1
                        host_consecutive_fails[domain] = cnt
                        if cnt >= host_fail_threshold:
                            host_circuit_open.add(domain)
                completed += 1
                if completed % 100 == 0 or completed == total:
                    logger.info(f"[质量检测] 进度: {completed}/{total} ({completed*100//total}%)")
                return (clean_url, r)

        if check_stop_flag():
            return None
        if host_fail_threshold > 0 and domain and domain in host_circuit_open:
            return _skip_circuit_result(clean_url, domain)
        if host_sem is not None:
            # 先拿 host_sem 再拿 http_semaphore，避免单个慢主机占满全局并发槽
            async with host_sem:
                if check_stop_flag():
                    return None
                if host_fail_threshold > 0 and domain and domain in host_circuit_open:
                    return _skip_circuit_result(clean_url, domain)
                return await _run_with_http_sem()
        return await _run_with_http_sem()

    connector = aiohttp.TCPConnector(limit=http_max_conn, ssl=False)
    timeout = aiohttp.ClientTimeout(total=config.check_timeout)
    fail_domains = {}

    logger.info(
        f"开始质量检测，原始 {raw_url_count} URL -> 去重后 {total} 个唯一 URL"
        f"（黑名单 {blacklisted_skipped}，私网IP {private_skipped}，死主机缓存 {dead_cached_skipped}，去重节省 {dedup_saved}），"
        f"HTTP 并发 {http_max_conn}，FFprobe 并发 {ffprobe_max_conn}，"
        f"熔断阈值 {host_fail_threshold}，HTTP 超时 {config.check_timeout}s"
        + (f"，FFprobe 超时 {config.ffprobe_timeout}s" if config.enable_ffprobe else "")
    )

    if unique_urls:
        async with aiohttp.ClientSession(connector=connector, timeout=timeout) as session:
            tasks = [asyncio.create_task(_worker(u)) for u in unique_urls]
            raw_results = await asyncio.gather(*tasks, return_exceptions=True)
    else:
        raw_results = []

    if total > completed and check_stop_flag():
        logger.info(f"[质量检测] 收到停止信号，跳过剩余 {total - completed} 个 URL")

    for item in raw_results:
        if item is None or isinstance(item, Exception):
            continue
        clean_url, r = item
        for cat, ch_name, orig_url in url_refs[clean_url]:
            results.setdefault(cat, {}).setdefault(ch_name, {})[orig_url] = r
        if r["status"] in ("ok", "ok_no_ts"):
            logger.debug(f"  OK  {clean_url}  ({r.get('detail', '')})")
        else:
            logger.debug(f"  FAIL {clean_url}  ({r.get('detail', '')})")
            domain = _get_domain(clean_url)
            if domain and r["status"] != "circuit_open":
                fail_domains.setdefault(domain, []).append(
                    {"url": clean_url, "status": r["status"], "detail": r.get("detail", "")}
                )

    # 更新并持久化死主机缓存（TTL 内跳过；若本轮恢复成功则移除）
    if dead_host_ttl_hours > 0:
        now = time.time()
        for host in host_circuit_open:
            dead_hosts_cache[host] = {
                "ts": now,
                "fails": host_consecutive_fails.get(host, host_fail_threshold),
            }
        for item in raw_results:
            if item is None or isinstance(item, Exception):
                continue
            clean_url, r = item
            if r.get("status") in ("ok", "ok_no_ts"):
                dead_hosts_cache.pop(_get_domain(clean_url), None)
        _save_dead_hosts(dead_hosts_cache)

    total_checked = failed = timeout_cnt = error_cnt = skipped_cnt = 0
    for cat_ch in results.values():
        for ch_urls in cat_ch.values():
            for r in ch_urls.values():
                total_checked += 1
                st = r["status"]
                if st == "failed":
                    failed += 1
                elif st == "timeout":
                    timeout_cnt += 1
                elif st in ("error", "empty"):
                    error_cnt += 1
                elif st in ("circuit_open", "blacklisted", "private_ip", "dead_cached", "stopped"):
                    skipped_cnt += 1
    ok_count = total_checked - failed - timeout_cnt - error_cnt - skipped_cnt
    logger.info(
        f"质量检测完成: 总计={total_checked} 通过={ok_count} 失败={failed} "
        f"超时={timeout_cnt} 错误={error_cnt} 跳过={skipped_cnt} "
        f"(熔断跳过唯一URL={circuit_skipped}, 熔断主机={len(host_circuit_open)})"
    )
    return results, fail_domains


def _resolution_ok(fp: dict, min_resolution_raw) -> bool:
    """支持 '1080'（按文档匹配宽度 >= 1080）或 '1920x1080' 格式；0/空/非数字表示不限制。"""
    s = str(min_resolution_raw or "0").strip().lower()
    if not s or s == "0":
        return True
    if "x" in s:
        parts = s.split("x", 1)
        if parts[0].isdigit() and parts[1].isdigit():
            min_w, min_h = int(parts[0]), int(parts[1])
            return fp.get("width", 0) >= min_w and fp.get("height", 0) >= min_h
        return True
    if s.isdigit():
        min_w = int(s)
        return min_w <= 0 or fp.get("width", 0) >= min_w
    return True


def filter_dead_urls(channels, check_results, accept_layers=("ffprobe", "deep")):
    """
    根据检测结果过滤失效源，返回过滤后的 channels。
    保留条件: status 为 "ok" 或 "ok_no_ts"，且 layer 在 accept_layers 中。
    """
    ffprobe_enabled = bool(getattr(config, "enable_ffprobe", True)) and _is_ffprobe_available()
    min_resolution = getattr(config, "min_resolution", "0")
    min_bitrate = getattr(config, "min_bitrate", 0)
    min_speed_kbps = getattr(config, "min_speed_kbps", 0)

    filtered = {}
    kept = 0
    removed = 0
    for cat, ch_dict in channels.items():
        filtered_cat = {}
        for ch_name, url_list in ch_dict.items():
            valid = []
            for url in url_list:
                r = check_results.get(cat, {}).get(ch_name, {}).get(url, {})
                fp = r.get("ffprobe", {})
                # 关闭 ffprobe 时无元数据，跳过分辨率和码率过滤以免误杀全部源
                resolution_ok = (not ffprobe_enabled) or _resolution_ok(fp, min_resolution)
                bitrate_ok = (not ffprobe_enabled) or (not min_bitrate) or fp.get("bitrate", 0) <= 0 or fp.get("bitrate", 0) >= min_bitrate
                speed_ok = (not min_speed_kbps) or r.get("deep", {}).get("speed_kbps", 0) >= min_speed_kbps
                if (
                    r.get("layer") in accept_layers
                    and r.get("status") in ("ok", "ok_no_ts")
                    and r.get("deep", {}).get("status") != "ok_unstable"
                    and resolution_ok
                    and bitrate_ok
                    and speed_ok
                ):
                    valid.append(url)
                else:
                    removed += 1
            if valid:
                filtered_cat[ch_name] = valid
                kept += len(valid)
        if filtered_cat:
            filtered[cat] = filtered_cat

    logger.info(f"过滤后: 保留 {kept} 个有效源，移除 {removed} 个失效源")
    return filtered


