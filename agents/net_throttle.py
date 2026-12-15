# -*- coding: utf-8 -*-
"""
net_throttle.py —— arXiv主机级请求节流（防自伤式429风暴）
================================================================
背景（2026-12-15 Render实据）: 检索救援循环对N篇失败论文逐篇触发
"arXiv API → S2反查 → arxiv.org/search HTML"三通道，几十条请求
背靠背连发，把 arxiv.org 自己打进 429/500，随后所有救援全部失败。

方案: 全局（进程级）闸门，保证对 arxiv.org 的连续请求间隔≥3秒
（arXiv官方礼貌限速），且429/500后按指数退避拉长间隔，成功后复位。

线程安全: 流水线尾部三阶段已并行化，检索可能在子线程运行，
用锁保护共享状态。
"""
import threading
import time

_ARXIV_HOSTS = ("arxiv.org", "export.arxiv.org")
_MIN_INTERVAL = 3.0          # arXiv官方礼貌限速: 3秒/请求
_BACKOFF_CAP = 30.0          # 429/500退避上限（秒）

_lock = threading.Lock()
_last_req = 0.0              # 上次请求的时刻（monotonic）
_penalty = 0.0               # 当前退避惩罚（秒），429/500累进


def arxiv_gate() -> None:
    """请求 arxiv.org 前调用: 阻塞到满足间隔（基础3秒+退避惩罚）"""
    global _last_req
    with _lock:
        wait = _MIN_INTERVAL + _penalty - (time.monotonic() - _last_req)
        if wait > 0:
            time.sleep(wait)
        _last_req = time.monotonic()


def arxiv_penalize() -> None:
    """收到429/500后调用: 下一请求额外等待（3→6→12→24→30封顶）"""
    global _penalty
    with _lock:
        _penalty = min(_BACKOFF_CAP, (_penalty or _MIN_INTERVAL) * 2)


def arxiv_reward() -> None:
    """请求成功(2xx/3xx)后调用: 复位退避惩罚"""
    global _penalty
    with _lock:
        _penalty = 0.0
