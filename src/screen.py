# -*- coding: utf-8 -*-
"""node-tool 筛选机制 (2026-12-25 移植, 替代原 mihomo 延迟单筛):

0. 砍国内/私有 IP (通了也不能翻墙, 纯噪声)
1. TCP 连接预筛 (不用 ping)
2. 真代理验证: 经代理请求 gstatic, 拿到 204 才算真能用, 同时记全握手延迟
3. 并发流下载测速: 每节点 4 流拉 cachefly 10MB, 模拟视频播放
4. 按实测速度排序, kbps<=1 的直接淘汰

http/https 代理走直连拨号 (可大并发); 其他协议仍走 mihomo 延迟验证,
再对延迟最低的一批用 mihomo 并行实例测速。
"""
import socket
import ssl
import time
from concurrent.futures import ThreadPoolExecutor

DOWN_HOST = "cachefly.cachefly.net"
DOWN_PATH = "/10mb.test"
LAT_HOST = "www.gstatic.com"
LAT_PATH = "/generate_204"


def is_private_ip(ip):
    try:
        p = [int(x) for x in str(ip).split(".")]
    except Exception:
        return False  # 域名不砍
    if len(p) != 4:
        return False
    if p[0] in (10, 127):
        return True
    if p[0] == 172 and 16 <= p[1] <= 31:
        return True
    if p[0] == 192 and p[1] == 168:
        return True
    return False


def is_cn_ip(ip):
    try:
        a, b = [int(x) for x in str(ip).split(".")[:2]]
    except Exception:
        return False
    if a in (111, 112, 113, 114, 115, 116, 117, 118, 119, 120, 121,
             122, 123, 124, 125, 218, 219, 220, 221, 222, 223,
             226, 227, 228, 229, 230, 231, 232, 233, 234, 235,
             236, 237, 238, 239):
        return True
    if a in (27, 36, 39, 42, 49, 58, 59, 60, 61, 101, 106, 110, 139,
             140, 141, 144, 150, 153, 159, 171, 175, 180, 182, 183,
             184, 185, 186, 187, 188, 202, 203, 210, 211):
        return True
    if a == 1 and (b <= 31 or b in (202, 204)):
        return True
    if a == 14:
        return True
    if a == 192 and b == 142:
        return True
    if 240 <= a <= 253:
        return True
    return False


def _tls(p):
    return bool(p.get("tls"))


def dial(p, timeout=6):
    raw = socket.create_connection((p["server"], int(p["port"])), timeout=timeout)
    if _tls(p):
        return ssl._create_unverified_context().wrap_socket(
            raw, server_hostname=str(p.get("servername") or p.get("sni") or p["server"]))
    return raw


def tcp_latency(p, timeout=3.5):
    t0 = time.perf_counter()
    try:
        with socket.create_connection((p["server"], int(p["port"])), timeout=timeout):
            return round((time.perf_counter() - t0) * 1000, 1)
    except Exception:
        return None


def proxy_check(p, timeout=8):
    s = None
    t0 = time.perf_counter()
    try:
        s = dial(p, timeout=timeout)
        s.settimeout(timeout)
        s.sendall(("GET http://%s%s HTTP/1.1\r\nHost: %s\r\nUser-Agent: Mozilla/5.0\r\nConnection: close\r\n\r\n"
                   % (LAT_HOST, LAT_PATH, LAT_HOST)).encode())
        first = s.recv(1024)
        if not first:
            return None
        line = first.split(b"\r\n")[0].decode(errors="ignore")
        if " 200" in line or " 204" in line:
            return round((time.perf_counter() - t0) * 1000, 1)
        return None
    except Exception:
        return None
    finally:
        try:
            if s:
                s.close()
        except Exception:
            pass


def _one_stream(p, dur):
    s = None
    try:
        s = dial(p, timeout=6)
        s.settimeout(8)
        s.sendall(("GET http://%s%s HTTP/1.1\r\nHost: %s\r\nUser-Agent: Mozilla/5.0\r\nConnection: close\r\n\r\n"
                   % (DOWN_HOST, DOWN_PATH, DOWN_HOST)).encode())
        first = s.recv(8192)
        if not first or b"200" not in first.split(b"\r\n")[0][:12]:
            return 0
        idx = first.find(b"\r\n\r\n")
        total = len(first) - (idx + 4) if idx >= 0 else len(first)
        t0 = time.perf_counter()
        while time.perf_counter() - t0 < dur:
            try:
                c = s.recv(65536)
            except socket.timeout:
                break
            if not c:
                break
            total += len(c)
        return max(total, 0)
    except Exception:
        return 0
    finally:
        try:
            if s:
                s.close()
        except Exception:
            pass


def throughput(p, streams=4, dur=2.0):
    with ThreadPoolExecutor(max_workers=streams) as pool:
        futs = [pool.submit(_one_stream, p, dur) for _ in range(streams)]
    return round(sum(f.result() for f in futs) / dur / 1024, 1)


def screen_http(proxies, on_log=lambda m: None, on_progress=None,
                streams=4, batch=20):
    """http 代理四阶段筛选, 返回按速度排序、kbps>1 的列表。"""
    pool = [p for p in proxies
            if not is_private_ip(p["server"]) and not is_cn_ip(p["server"])]
    on_log(f"阶段0 砍国内/私有: {len(proxies)} -> {len(pool)}")

    alive = []
    for i in range(0, len(pool), 100):
        b = pool[i:i + 100]
        with ThreadPoolExecutor(max_workers=200) as ex:
            lats = list(ex.map(tcp_latency, b))
        alive += [p for p, l in zip(b, lats) if l is not None]
        on_progress and on_progress(f"TCP 预筛 {min(i + 100, len(pool))}/{len(pool)}")
    on_log(f"阶段1 TCP 可达: {len(alive)}")

    good = []
    for i in range(0, len(alive), 60):
        b = alive[i:i + 60]
        with ThreadPoolExecutor(max_workers=60) as ex:
            res = list(ex.map(proxy_check, b))
        for p, l in zip(b, res):
            if l is not None:
                p["_delay"] = int(l)
                good.append(p)
        on_progress and on_progress(f"代理验证 {min(i + 60, len(alive))}/{len(alive)}")
    on_log(f"阶段2 真代理可用: {len(good)}")

    # 只给延迟最低的 300 个测速, 否则云端一轮跑一小时以上
    good.sort(key=lambda p: p["_delay"])
    good = good[:300]
    on_log(f"阶段3 测速候选(延迟最低): {len(good)}")
    results = []
    for i in range(0, len(good), batch):
        b = good[i:i + batch]
        with ThreadPoolExecutor(max_workers=batch) as ex:
            speeds = list(ex.map(lambda p: throughput(p, streams), b))
        for p, sp in zip(b, speeds):
            p["_kbps"] = sp
            p.setdefault("_unlock", {})
            results.append(p)
        on_progress and on_progress(f"并发测速 {len(results)}/{len(good)}")
    ok = [p for p in results if (p.get("_kbps") or 0) > 1]
    ok.sort(key=lambda p: (-p["_kbps"], p["_delay"]))
    on_log(f"阶段3 有真实速度: {len(ok)}"
           + (f", 最快 {ok[0]['_kbps']:.0f}KB/s" if ok else ""))
    return ok
