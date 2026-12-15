"""
gap_finder.py —— P1-2 研究空白发现（选题雷达）
=============================================
任务书要求用 mode3 的“A+B 组合检索数量信号”发现空白。但现有 mode3 的
`_oa_search/_s2_search/_arxiv_search` 全部 `return hits`（最多10条），
把 `meta.count` 丢了——用截断后的 len(hits) 做空白评分会把 5000 篇和
15 篇的组合判成一样，答辩时站不住脚。

本模块不复用那三个截断函数，而是直接向 OpenAlex 取 `meta.count` 与
`group_by=publication_year` 的年分布，一次请求同时拿到总数和趋势。
判级不用“谁少谁第一”，而是四个可解释信号：
  1. 绝对量 N(A+B)
  2. 双向渗透率 ρ = min(N(A+B)/N(A), N(A+B)/N(B))
  3. 趋势 τ = 近2年篇数 / 总篇数（以及近2年 vs 前2年的增量）
  4. 同域近邻对照 A+B_ref：LLM 给 B 的成熟近邻词，N(A+B)/N(A+B_ref)
     ——控制“检索词写得不好”这个最大混杂因素。

分级（与答辩话术一一对应）：
  🔴 红海/新赛道   N≥50 且 τ≥0.7
  🟡 早期蓝海     10≤N<100 且 τ≥0.5 且近2年>前2年
  🟢 空白候选     N≤10 且相对稀缺 且 LLM 合理性闸门通过
  ⚫ 伪空白       N=0 且 B 域本身过窄（<500），或 LLM 判无科学意义
  ⚪ 观察         其余（证据不足，不硬报结论）

对外接口：
  scan(pairs)     -> 计数矩阵（硬数据，不依赖LLM也可跑）
  report(token)   -> LLM 闸门 + 选题建议 + 可渲染卡片规格
"""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests

import cache
import config
import llm_client
import models

OA_BASE = "https://api.openalex.org/works"
UA = "albxx-gap-finder/1.0 (research gap discovery; mailto:albxx@example.com)"
_SESSION = requests.Session()
_QUOTA_OUT = False          # “Insufficient budget” 型429：当天不再发请求
_SCAN_PATH = os.path.join(config.DATA_DIR, "gap_scans.json")
_SCAN_LOCK = threading.Lock()
_SCAN_TTL = 6 * 3600


# ------------------------------------------------------------------
# 一、OpenAlex 计数层（唯一计数源，口径固定可复现）
# ------------------------------------------------------------------
def _clean_phrase(s: str) -> str:
    """清掉会破坏 OpenAlex filter 语法的字符，保留词组内部空格"""
    s = re.sub(r"[,:;|()\[\]{}]", " ", str(s or ""))
    return re.sub(r"\s+", " ", s).strip()


def _filter_for(query: str) -> str:
    """多个短语用引号包裹做 AND（与检索式展示口径一致）。

    必须先把引号内的整个短语抽出来再拼 filter——直接 split() 会把
    "large language model" 拆成三个单词各自加引号，语义完全不同。
    """
    q = query.strip()
    parts = re.findall(r'"([^"]+)"', q)
    if not parts:
        parts = [p for p in re.split(r"\s*\+\s*|\s+", q) if p]
    return ("title_and_abstract.search:"
            + " ".join(f'"{_clean_phrase(p)}"' for p in parts if p))


def _parse_payload(data: dict) -> dict:
    """group_by 响应：meta.count 是分组数，真实总数必须把 groups 求和"""
    groups = data.get("groups") or []
    if groups:
        years = {}
        total = 0
        for g in groups:
            y = str(g.get("key") or "")
            if not y.isdigit():
                continue
            c = int(g.get("count") or 0)
            years[y] = c
            total += c
        return {"count": total, "years": years}
    count = (data.get("meta") or {}).get("count")
    return {"count": int(count) if count is not None else None, "years": {}}


def oa_count(query: str, group_by: bool = False) -> dict:
    """
    返回 {"count": int|None, "years": {年:篇数}, "error": str}。
    只缓存200成功响应；429/5xx 绝不入库（沿用 cache.py 的契约）。
    """
    global _QUOTA_OUT
    query = _clean_phrase(query)
    if not query:
        return {"count": None, "years": {}, "error": "空检索词"}
    params = {"filter": _filter_for(query), "per_page": 1}
    if group_by:
        params["group_by"] = "publication_year"
    ck = cache.make_key("gapfinder", params)
    hit = cache.get(ck)
    if hit is not None:
        return dict(hit)

    if _QUOTA_OUT:
        return {"count": None, "years": {}, "error": "OpenAlex 当日额度已耗尽"}

    for attempt in range(2):
        try:
            t0 = time.perf_counter()
            resp = _SESSION.get(OA_BASE, params=params,
                                headers={"User-Agent": UA}, timeout=25)
            if resp.status_code == 429:
                body = resp.text[:300]
                ra = resp.headers.get("Retry-After", "")
                if "Insufficient budget" in body or (
                        ra.isdigit() and int(ra) > 3600):
                    _QUOTA_OUT = True
                    return {"count": None, "years": {},
                            "error": "OpenAlex 当日免费额度已耗尽（UTC午夜重置）"}
                if attempt == 0:
                    time.sleep(6)   # 匿名检索集群偶发限流，短退避一次
                    continue
                return {"count": None, "years": {}, "error": "OpenAlex 429 限流"}
            resp.raise_for_status()
            payload = _parse_payload(resp.json())
            payload["error"] = ""
            cache.put(ck, payload)
            cache.log_request("gapfinder", ck,
                              (time.perf_counter() - t0) * 1000, "ok")
            return payload
        except Exception as e:
            if attempt == 0:
                time.sleep(3)
                continue
            return {"count": None, "years": {}, "error": f"请求失败: {str(e)[:120]}"}
    return {"count": None, "years": {}, "error": "请求失败"}


def _phrase(a: str, b: str = "") -> str:
    return f'"{_clean_phrase(a)}"' + (f' + "{_clean_phrase(b)}"' if b else "")


def _year_stats(years: dict[str, int], total: int | None = None
                ) -> tuple[float | None, bool]:
    """近2年占比 τ、是否增长（近2年 > 前2年）。

    注意分母用全量 N(A+B) 而不是分组求和：year groups 只覆盖有论文年份，
    早期零散论文可能落在未展示的年份组，用分组和会虚高 τ 把空白误判为红海。
    """
    if not years:
        return None, False
    y = datetime.date.today().year
    recent = sum(v for k, v in years.items()
                 if k.isdigit() and y - 1 <= int(k) <= y)
    prev = sum(v for k, v in years.items()
               if k.isdigit() and y - 3 <= int(k) <= y - 2)
    denom = total if total is not None else sum(years.values())
    tau = round(recent / denom, 4) if denom else 0.0
    return tau, recent > prev


def _score_signal(sig: models.GapSignal) -> None:
    """四级判级 + 0-100 空白分。分级是“区间筛选”，绝不取最小值排序。"""
    n, na, nb = sig.n_ab, sig.n_a, sig.n_b
    if n is None or na is None or nb is None or min(na, nb) <= 0:
        sig.level, sig.reason_rule = "观察", "计数失败或领域基数未知，不下结论"
        return
    sig.rho = round(min(n / na, n / nb), 5)
    sig.tau, growing = _year_stats(sig.years, n)
    tau = sig.tau if sig.tau is not None else 0.0
    if sig.n_ref:
        sig.ref_ratio = round(n / sig.n_ref, 5)

    if n == 0 and min(na, nb) < 500:
        sig.level, sig.score = "伪空白", 5.0
        sig.reason_rule = f"B 域仅 {nb} 篇（A 域 {na} 篇），零命中来自术语过窄而非无人研究"
    elif n >= 50 and tau >= 0.7:
        sig.level, sig.score = "红海/新赛道", 10.0
        sig.reason_rule = f"N={n} 且近2年占 {tau:.0%}，已爆发，切入即红海"
    elif 10 <= n < 100 and tau >= 0.5 and growing:
        sig.level, sig.score = "早期蓝海", 45.0
        sig.reason_rule = f"N={n}、近2年占 {tau:.0%} 且逐年递增，处于早期布局窗口"
    elif ((n <= 10 or (n < 50 and tau < 0.5))
          and sig.ref_ratio is not None and sig.ref_ratio <= 0.5):
        sig.level, sig.score = "空白候选", 80.0
        sig.reason_rule = (f"N={n}、渗透率 {sig.rho:.3%}，仅为同域对照的 "
                           f"{sig.ref_ratio:.0%}——需通过合理性闸门")
    else:
        sig.level, sig.score = "观察", 30.0
        sig.reason_rule = (f"N={n}、渗透率 {sig.rho:.3%}"
                           + (f"、近2年占 {tau:.0%}" if sig.tau is not None else "")
                           + "，未同时满足空白判据")


# ------------------------------------------------------------------
# 二、变体规划（1次LLM/主题对）与计数矩阵
# ------------------------------------------------------------------
def plan_variants(pairs: list[dict]) -> dict:
    """为每个 A×B 规划标准英文变体 + 同域近邻对照词，失败时降级为原词"""
    fallback = {}
    for p in pairs:
        a, b = p["a"], p["b"]
        fallback[f"{a}|{b}"] = models.GapVariantPair(
            a_variants=[a], b_variants=[b], controls=[], rationale="变体规划失败，使用原词")
    if not pairs:
        return fallback
    lines = "\n".join(f"{i+1}. A={p['a']} ; B={p['b']}"
                      for i, p in enumerate(pairs))
    try:
        result = llm_client.chat_json([
            {"role": "system", "content": (
                "你是学术检索专家。为每个交叉领域的A、B各给出标准英文检索词变体，"
                "并为B给出同领域更成熟的近邻方向，用作检索量对照。"
                "要求：变体必须是学界通用表达（同义词或上位词），首个必须是用户原词；"
                "controls 必须是与B同层次但更成熟的方向（如B=深海观测站则给海洋观测/水下传感网），"
                "严禁给荒诞词。只输出JSON，不输出解释性文字。")},
            {"role": "user", "content": lines},
        ], models.GapVariantSet, temperature=0.3,
            max_retries=1, parse_rounds=2)
    except Exception as e:
        print(f"[选题雷达] 变体规划失败，降级原词: {e}")
        return fallback

    out = dict(fallback)
    for i, p in enumerate(pairs):
        key = f"{p['a']}|{p['b']}"
        if i < len(result.pairs):
            v = result.pairs[i]
            # 强制把用户原词放在首位（模型偶尔会改写/漏掉）
            av = [p["a"]] + [x for x in v.a_variants if x.lower() != p["a"].lower()]
            bv = [p["b"]] + [x for x in v.b_variants if x.lower() != p["b"].lower()]
            out[key] = models.GapVariantPair(
                a_variants=av[:4], b_variants=bv[:4],
                controls=v.controls[:3], rationale=v.rationale)
    return out


def _scan_pair(pair: dict, variant: models.GapVariantPair) -> models.GapTopicScan:
    """对一组 A×B 跑变体矩阵 + 同域对照，全部计数来自 OpenAlex"""
    topic = models.GapTopicScan(a=pair["a"], b=pair["b"], variants=variant)
    av, bv = variant.a_variants, variant.b_variants

    # 任务表：(标签, query, group_by)。组合词需要年分布→group_by=True
    tasks: dict[tuple[str, bool], str] = {}
    for a in av:
        tasks[("a|" + a, False)] = _phrase(a)
    for b in bv:
        tasks[("b|" + b, False)] = _phrase(b)
    for a in av:
        for b in bv:
            tasks[(f"ab|{a}|{b}", True)] = _phrase(a, b)
    for c in variant.controls:
        tasks[("ref|" + av[0] + "|" + c, False)] = _phrase(av[0], c)

    results: dict[tuple[str, bool], dict] = {}
    with ThreadPoolExecutor(max_workers=4) as ex:
        futs = {ex.submit(oa_count, q, gb): key
                for key, q in tasks.items()
                for gb in [key[1]]}
        for fut in as_completed(futs):
            results[futs[fut]] = fut.result()

    for a in av:
        for b in bv:
            key = (f"ab|{a}|{b}", True)
            r = results.get(key, {})
            years = r.get("years") or {}
            if r.get("count") is None and not r.get("error"):
                # group_by 偶发限流：退化为不带年分布的纯计数
                r = oa_count(tasks[key], False)
            sig = models.GapSignal(
                a=a, b=b, query=tasks[key].replace('"', ''),
                n_a=results.get(("a|" + a, False), {}).get("count"),
                n_b=results.get(("b|" + b, False), {}).get("count"),
                n_ab=r.get("count"), years=years,
                errors=[e for e in (r.get("error") or "",) if e],
            )
            refs = [results.get(("ref|" + av[0] + "|" + c, False), {}).get("count")
                    for c in variant.controls]
            refs = [x for x in refs if x is not None]
            if refs:
                sig.n_ref = max(refs)
                sig.ref_query = " + ".join(variant.controls)
            _score_signal(sig)
            topic.signals.append(sig)
    topic.signals.sort(key=lambda s: (-(s.score or 0), s.n_ab or 0))
    topic.errors = sorted({e for s in topic.signals for e in s.errors})
    return topic


def scan(pairs: list[dict]) -> dict:
    """两段式第一段：只返回硬计数矩阵（无LLM报告），可单独展示。"""
    t0 = time.perf_counter()
    variants = plan_variants(pairs)
    topics = []
    for p in pairs:
        try:
            topics.append(_scan_pair(p, variants[f"{p['a']}|{p['b']}"]))
        except Exception as e:
            topics.append(models.GapTopicScan(a=p["a"], b=p["b"],
                                              errors=[f"扫描失败: {str(e)[:120]}"]))
    payload = {"topics": [t.model_dump() for t in topics],
               "elapsed": round(time.perf_counter() - t0, 2)}
    token = hashlib.sha1(json.dumps(payload, ensure_ascii=False, sort_keys=True)
                         .encode("utf-8")).hexdigest()[:12]
    payload["token"] = token
    _save_scan(token, payload)
    return payload


# ------------------------------------------------------------------
# 三、LLM 合理性闸门 + 选题建议 + 卡片规格
# ------------------------------------------------------------------
LEVEL_META = {
    "红海/新赛道": ("🔴 红海/新赛道", "var(--red)", "var(--red-lt)"),
    "早期蓝海": ("🟡 早期蓝海", "var(--amber)", "var(--amber-lt)"),
    "空白候选": ("🟢 空白候选", "var(--green)", "var(--green-lt)"),
    "伪空白": ("⚫ 伪空白", "var(--muted)", "var(--bg)"),
    "观察": ("⚪ 观察", "var(--muted)", "var(--bg)"),
}


def _gate(items: list[models.GapSignal]) -> dict[str, models.GapSuggestion]:
    """对低命中组合一次性做合理性判定（1次LLM），失败全部退回程序化判定"""
    keys = [s.query for s in items]
    if not keys:
        return {}
    lines = "\n".join(f"{i+1}. key={json.dumps(k, ensure_ascii=False)}"
                      for i, k in enumerate(keys))
    try:
        r = llm_client.chat_json([
            {"role": "system", "content": (
                "你是研究生选题助手。判断每个交叉组合是否有明确科学意义，"
                "并给出可执行的中文选题。规则：\n"
                "1. plausible=true 仅当两个领域存在真实的问题交叉（能说清用什么方法解决什么场景的什么难题）；"
                "拼凑词、过窄无研究共同体、纯字面组合一律 false；\n"
                "2. reason 必须基于两个领域本身，不许空泛夸赞；\n"
                "3. key 必须原样回填输入的 key 字符串；\n"
                "4. plausible=false 时 title 和 suggestion 填空字符串。只输出JSON。")},
            {"role": "user", "content": lines},
        ], models.GapSuggestionSet, temperature=0.4,
            max_retries=1, parse_rounds=2)
        return {s.key: s for s in r.suggestions if s.key in keys}
    except Exception as e:
        print(f"[选题雷达] 合理性闸门失败: {e}")
        return {}


def _card_spec(sig: models.GapSignal, sug: models.GapSuggestion | None,
               rank: int) -> dict:
    label, color, bg = LEVEL_META.get(sig.level, LEVEL_META["观察"])
    who = f"{sig.a} × {sig.b}"
    if sug and sug.reason:
        claim = f"「{who}」{sug.reason}"
    else:
        claim = f"「{who}」{sig.reason_rule}。"
    blocks = [f'<div class="vlvl"><b>判定依据</b>：{_esc(sig.reason_rule)}</div>']
    if sug and sug.title:
        blocks.append(f'<div class="vlvl"><b>建议选题</b>：{_esc(sug.title)}'
                      + (f'<br><b>切入方式</b>：{_esc(sug.suggestion)}'
                         if sug.suggestion else "") + "</div>")
    note = f"渗透率 {sig.rho:.3%}（双向取小）" if sig.rho is not None else "渗透率 —"
    if sig.tau is not None:
        note += f" · 近2年占比 {sig.tau:.0%}"
    if sig.ref_ratio is not None:
        note += f" · 相对同域对照 {sig.ref_ratio:.0%}（A+{sig.ref_query}）"
    return {
        "color": color, "bg": bg,
        "badge": label,
        "meta": [{"cls": "veid", "html": _esc(who)},
                 {"cls": "vpaper", "html": f"候选 #{rank}"}],
        "claim": _esc(claim),
        "blocks": blocks,
        "evidence": {
            "formula": sig.query,
            "nA": sig.n_a, "nB": sig.n_b, "nAB": sig.n_ab,
            "years": sig.years, "note": note,
        },
    }


def _esc(s: str) -> str:
    """后端只做最小转义，前端 verdictCard 仍会 esc 一次（防双转义用纯文本）"""
    return str(s or "").replace("\n", " ")


def report(token: str) -> dict:
    """两段式第二段：对低命中组合做 LLM 闸门，输出可渲染的卡片规格。"""
    t0 = time.perf_counter()
    scan_data = _load_scan(token)
    if scan_data is None:
        raise ValueError("扫描结果不存在或已过期，请重新扫描")
    topics = scan_data["topics"]
    # 只对“可能成为空白”或“伪空白”的组合做闸门；N大的红海/早期蓝海无需LLM
    low = [models.GapSignal(**s) for t in topics for s in t["signals"]
           if (s.get("n_ab") or 0) <= 10]
    sug_map = _gate(low[:16])
    cards = []
    for t in topics:
        for i, s in enumerate(t["signals"], 1):
            sig = models.GapSignal(**s)
            sug = sug_map.get(sig.query)
            if sug:
                if not sug.plausible:
                    sig.level = "伪空白"
                    sig.score = 5.0
                    sig.reason_rule = f"LLM 合理性闸门未通过：{sug.reason}"
                elif sig.level == "观察":
                    sig.level = "空白候选"
                    sig.score = 80.0
            if sig.level == "伪空白" or sig.level == "观察":
                continue   # 伪空白与信息不足不入候选区，避免误导选题
            cards.append(_card_spec(sig, sug, len(cards) + 1))
    cards.sort(key=lambda c: 0 if "空白候选" in c["badge"] else
                       1 if "蓝海" in c["badge"] else 2)
    for i, c in enumerate(cards, 1):
        c["meta"][1]["html"] = f"候选 #{i}"
    return {"token": token, "cards": cards,
            "elapsed": round(time.perf_counter() - t0, 2),
            "llm_gated": len(sug_map)}


# ------------------------------------------------------------------
# 四、扫描结果暂存（文件持久化，服务重启后短时仍可用）
# ------------------------------------------------------------------
def _save_scan(token: str, payload: dict) -> None:
    with _SCAN_LOCK:
        os.makedirs(config.DATA_DIR, exist_ok=True)
        data = _load_scan_unlocked()
        data[token] = {**payload, "ts": time.time()}
        # 只留最近20个、6小时内的结果
        data = {k: v for k, v in data.items()
                if time.time() - v.get("ts", 0) < _SCAN_TTL}
        for k in sorted(data, key=lambda x: data[x].get("ts", 0))[:-20]:
            del data[k]
        with open(_SCAN_PATH, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)


def _load_scan_unlocked() -> dict:
    try:
        with open(_SCAN_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}


def _load_scan(token: str) -> dict | None:
    with _SCAN_LOCK:
        data = _load_scan_unlocked().get(token)
    if data and time.time() - data.get("ts", 0) < _SCAN_TTL:
        return data
    return None
