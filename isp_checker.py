# -*- coding: utf-8 -*-
import bisect
import ipaddress
import logging
import os
import tempfile
import threading
import time
import urllib.request
from datetime import datetime, timedelta

logger = logging.getLogger(__name__)

ORG_MAP = {
    "chinanet": "China Telecom",
    "cmcc": "China Mobile",
    "unicom": "China Unicom",
    "cernet": "China Education & Research Network",
    "cstnet": "China Science & Technology Network",
    "drpeng": "Dr.Peng",
    "chinanet46": "China Telecom",
    "cmcc46": "China Mobile",
    "unicom46": "China Unicom",
    "cernet46": "China Education & Research Network",
    "cstnet46": "China Science & Technology Network",
    "drpeng46": "Dr.Peng",
}

CIDR_FILES = ["chinanet46.txt", "cmcc46.txt", "unicom46.txt", "cernet46.txt", "cstnet46.txt", "drpeng46.txt"]
RAW_URL_BASE = "https://raw.githubusercontent.com/gaoyifan/china-operator-ip/ip-lists/"
CACHE_DIR = os.path.join(tempfile.gettempdir(), "iptv_isp_cache")
CACHE_EXPIRY_HOURS = 12


class ISPChecker:
    def __init__(self, cache_dir=CACHE_DIR, expiry_hours=CACHE_EXPIRY_HOURS):
        self._cache_dir = cache_dir
        self._expiry = timedelta(hours=expiry_hours)
        self._lock = threading.RLock()
        self._v4 = {}
        self._v6 = {}
        self._v4_starts = []
        self._v4_ranges = []  # list of (start_int, end_int, display_name)
        self._v6_starts = []
        self._v6_ranges = []
        self._last_load = None
        self._load_if_needed()

    def _cache_path(self, filename):
        return os.path.join(self._cache_dir, filename)

    def _is_file_expired(self, path):
        try:
            age = time.time() - os.path.getmtime(path)
            return age > self._expiry.total_seconds()
        except OSError:
            return True

    def _need_reload(self):
        if self._last_load is None:
            return True
        return datetime.now() - self._last_load > self._expiry

    def _load_if_needed(self):
        with self._lock:
            if not self._need_reload():
                return
            self._load_all()
            self._last_load = datetime.now()
            total_v4 = len(self._v4_ranges)
            total_v6 = len(self._v6_ranges)
            logger.info(
                f"[ISP] CIDR 数据已加载，运营商 {len(self._v4)} 个，IPv4={total_v4} 段，IPv6={total_v6} 段"
            )

    def _build_index(self, net_map):
        ranges = []
        for operator, net_list in net_map.items():
            display_name = ORG_MAP.get(operator, operator)
            if not net_list:
                continue
            for net in ipaddress.collapse_addresses(net_list):
                ranges.append((int(net.network_address), int(net.broadcast_address), display_name))
        ranges.sort(key=lambda item: (item[0], item[1]))
        starts = [item[0] for item in ranges]
        return starts, ranges

    def _load_all(self):
        os.makedirs(self._cache_dir, exist_ok=True)
        self._v4 = {}
        self._v6 = {}
        for fname in CIDR_FILES:
            local = self._cache_path(fname)
            if not os.path.isfile(local) or self._is_file_expired(local):
                self._download(fname, local)
            if os.path.isfile(local):
                self._parse(fname, local)
        self._v4_starts, self._v4_ranges = self._build_index(self._v4)
        self._v6_starts, self._v6_ranges = self._build_index(self._v6)

    def _download(self, filename, local_path):
        url = RAW_URL_BASE + filename
        tmp_path = None
        try:
            with urllib.request.urlopen(url, timeout=15) as resp:
                data = resp.read()
            if not data:
                logger.warning(f"[ISP] 下载 {filename} 返回空内容")
                return
            fd, tmp_path = tempfile.mkstemp(dir=self._cache_dir, prefix=f".{filename}.")
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            os.replace(tmp_path, local_path)
            tmp_path = None
            logger.debug(f"[ISP] 下载 {filename} 成功 ({len(data)} bytes)")
        except Exception as e:
            logger.warning(f"[ISP] 下载 {filename} 失败: {e}")
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

    def _parse(self, filename, path):
        operator = filename.replace(".txt", "")
        display_name = ORG_MAP.get(operator, operator)
        v4_nets = []
        v6_nets = []
        try:
            with open(path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#"):
                        continue
                    try:
                        net = ipaddress.ip_network(line, strict=False)
                        (v4_nets if net.version == 4 else v6_nets).append(net)
                    except ValueError:
                        continue
        except Exception as e:
            logger.warning(f"[ISP] 解析 {filename} 失败: {e}")
            return
        self._v4.setdefault(operator, []).extend(v4_nets)
        self._v6.setdefault(operator, []).extend(v6_nets)
        logger.debug(f"[ISP] {display_name}: IPv4={len(v4_nets)} 条, IPv6={len(v6_nets)} 条")

    def get_isp(self, ip_str):
        self._load_if_needed()
        try:
            addr = ipaddress.ip_address(str(ip_str).strip())
        except ValueError:
            return None
        addr_int = int(addr)
        with self._lock:
            if addr.version == 4:
                starts, ranges = self._v4_starts, self._v4_ranges
            else:
                starts, ranges = self._v6_starts, self._v6_ranges
        idx = bisect.bisect_right(starts, addr_int) - 1
        while idx >= 0:
            start, end, display_name = ranges[idx]
            if addr_int <= end:
                return display_name
            # If previous interval starts well before and ranges rarely overlap,
            # break once start gaps are unlikely to contain addr_int.
            if idx == 0 or ranges[idx - 1][1] < addr_int:
                break
            idx -= 1
        return None

    def is_allowed(self, ip_str, allowed):
        if not allowed:
            return True
        isp = self.get_isp(ip_str)
        if isp is None:
            return True
        return isp in allowed


_isp_checker = None
_isp_checker_lock = threading.Lock()

def get_isp_checker():
    global _isp_checker
    if _isp_checker is None:
        with _isp_checker_lock:
            if _isp_checker is None:
                _isp_checker = ISPChecker()
    return _isp_checker
