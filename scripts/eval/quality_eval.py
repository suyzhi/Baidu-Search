"""独立标注集与多维离线完整性评测：标签固定，不调用评分函数来判定结果是否正确。

precision 使用实际返回的 top-k 条目为分母；recall 的分母包括漏搜的标注相关条目。
NDCG 区分完全符合查询(2)、主题相关但版本/形式不符(1)、无关(0)。
支持 --suite all|ranking|extract|routing|config 执行排序、抽取、路由与配置完整性回归门禁。
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from pansearch.adapters.apisources import load_apis
from pansearch.catalog import load_catalog
from pansearch.core.config import alias_config
from pansearch.core.models import PanType, RawHit
from pansearch.index import TgIndex, TgMessage
from pansearch.index.parser import rows_to_hits
from pansearch.parsing.dedupe import build_resources
from pansearch.parsing.extract import excerpt, extract_from_text
from pansearch.parsing.query import split_query
from pansearch.parsing.routing import classify
from pansearch.search.filters import alias_queries
from pansearch.search.score import confidently_irrelevant, score_all, sort_resources


def metrics(returned: list[str], grades: dict[str, int], k: int = 10) -> dict:
    top = returned[:k]
    relevant = {key for key, grade in grades.items() if grade > 0}
    found = set(top) & relevant
    gains = [grades.get(key, 0) for key in top]
    ideal = sorted(grades.values(), reverse=True)[:k]

    def dcg(values):
        return sum((2 ** grade - 1) / math.log2(i + 2) for i, grade in enumerate(values))

    return {
        "precision": len(found) / len(top) if top else 0.0,
        "recall": len(found) / len(relevant) if relevant else 1.0,
        "ndcg": dcg(gains) / dcg(ideal) if dcg(ideal) else 1.0,
        "returned": len(top),
        "relevant": len(relevant),
        "missing": sorted(relevant - set(top)),
        "false_positives": [key for key in top if grades.get(key, 0) == 0],
    }


def evaluate(fixture: Path | None = None) -> dict:
    """运行独立标注排序评测（保持向后兼容返回结构）。"""
    cases = json.loads((fixture or ROOT / "tests/fixtures/search_judgments.json").read_text())
    results = []
    with tempfile.TemporaryDirectory(prefix="pansearch-quality-") as tmp:
        for i, case in enumerate(cases):
            idx = TgIndex(Path(tmp) / f"{i}.sqlite3")
            try:
                docs = case["documents"]
                idx.upsert([
                    TgMessage(
                        "judged",
                        j,
                        None,
                        doc["title"],
                        [{"url": f'https://pan.quark.cn/s/{doc["id"]}'}],
                    )
                    for j, doc in enumerate(docs)
                ])
                queries = list(dict.fromkeys([
                    " ".join(split_query(case["query"])),
                    *alias_queries(case["query"]),
                ]))
                hits = []
                for q in queries:
                    got = rows_to_hits(idx.search(q, limit=400), q)
                    for rank, h in enumerate(got):
                        h.query, h.rank = q, rank
                    hits.extend(got)
                resources = build_resources(hits)
                for r in resources:
                    r.queries = queries
                score_all(resources, case["query"])
                resources = sort_resources([
                    r for r in resources if not confidently_irrelevant(r, case["query"])
                ])
                returned = [r.url.rsplit("/", 1)[-1] for r in resources]
                results.append({
                    "query": case["query"],
                    **metrics(returned, {d["id"]: d["grade"] for d in docs}),
                })
            finally:
                idx.close()
    summary = {
        name: sum(r[name] for r in results) / len(results)
        for name in ("precision", "recall", "ndcg")
    }
    summary["queries"] = len(results)
    summary["gate"] = all(summary[name] >= 0.95 for name in ("precision", "recall", "ndcg"))
    return {"summary": summary, "results": results}


def evaluate_extract() -> dict:
    """离线抽取与提取码配对回归检查。"""
    failures: list[str] = []
    checks = 0

    def check(name: str, cond: bool, detail: str = "") -> None:
        nonlocal checks
        checks += 1
        if not cond:
            failures.append(f"{name}: {detail}" if detail else name)

    h1 = extract_from_text("沙丘2 (2024) https://pan.quark.cn/s/abc123", source="t", kind="tg")
    check("year_not_pwd", len(h1) == 1 and h1[0].pwd is None, repr(h1))

    h2 = extract_from_text("周杰伦 [FLAC] https://pan.baidu.com/s/1abcdef", source="t", kind="tg")
    check("flac_not_pwd", len(h2) == 1 and h2[0].pwd is None, repr(h2))

    h3 = extract_from_text("https://pan.baidu.com/s/1abcdef 提取码:abcd复制这段内容", source="t", kind="tg")
    check("cjk_adjacent_pwd", len(h3) == 1 and h3[0].pwd == "abcd", repr(h3))

    h4 = extract_from_text("LeetCode 1024 刷题 https://pan.quark.cn/s/abc123", source="t", kind="tg")
    check("leetcode_not_pwd", len(h4) == 1 and h4[0].pwd is None, repr(h4))

    h5 = extract_from_text(
        "https://pan.baidu.com/s/1AAA111 提取码(abcd) 另一个 https://pan.baidu.com/s/1BBB222",
        source="t",
        kind="tg",
    )
    by_url = {h.url: h.pwd for h in h5}
    check(
        "no_cross_link_pwd_leak",
        by_url.get("https://pan.baidu.com/s/1AAA111") == "abcd"
        and by_url.get("https://pan.baidu.com/s/1BBB222") is None,
        repr(by_url),
    )

    h6 = extract_from_text(
        "沙丘 (2024) magnet:?xt=urn:btih:0F0F45F06F13C55DF3384E4253FA6F69E99B73DF",
        source="t",
        kind="tg",
    )
    check("magnet_no_pwd", len(h6) == 1 and h6[0].pwd is None, repr(h6))

    ex = excerpt("前文频道介绍 " * 20 + "周傑倫 無損 專輯", "周杰伦", 40)
    check("traditional_excerpt", "周傑倫" in ex, repr(ex))

    return {
        "passed": checks - len(failures),
        "total": checks,
        "failures": failures,
        "gate": not failures,
    }


def evaluate_routing() -> dict:
    """离线垂直路由与别名反误触发检查。"""
    failures: list[str] = []
    checks = 0

    def check(name: str, cond: bool, detail: str = "") -> None:
        nonlocal checks
        checks += 1
        if not cond:
            failures.append(f"{name}: {detail}" if detail else name)

    routing_cases = [
        ("machine learning paper", ["academic"]),
        ("Google Chrome", []),
        ("Ghost in the Shell", []),
        ("Guitar Guide", []),
        ("Dawn of the Dead", []),
        ("Nova Launcher", []),
    ]
    for query, expected in routing_cases:
        got = classify(query)
        check(f"route:{query}", got == expected, f"got={got!r} expected={expected!r}")

    check("route_t2s_music", "music" in classify("周杰倫 無損"))
    check("route_t2s_comic", "comic" in classify("海賊王 漫畫"))

    alias_false_positives = [
        "水果篮子",
        "逻辑学 教材",
        "波浪理论",
        "臭氧层 纪录片",
        "维也纳新年音乐会",
        "喷火龙",
        "远古巨兽",
    ]
    for query in alias_false_positives:
        got = alias_queries(query)
        check(f"alias_no_fp:{query}", got == [], f"got={got!r}")

    check("alias_longest_serum", alias_queries("血清合成器") == ["serum"], repr(alias_queries("血清合成器")))
    check("alias_unambiguous", alias_queries("大气合成器") == ["omnisphere"])
    check("alias_context_positive", alias_queries("水果 编曲") == ["fl studio 编曲"])

    return {
        "passed": checks - len(failures),
        "total": checks,
        "failures": failures,
        "gate": not failures,
    }


def _sample_api_url(api: dict) -> str:
    """为 config/apis.yaml 中的每条启用 API 构造代表性 URL，验证能否经 build_resources 存活。"""
    tmpl = api.get("link_template")
    if tmpl:
        sample = re.sub(r"\{[a-zA-Z0-9_.]+\}", "sample123", str(tmpl))
        return sample
    url = str(api.get("url") or "")
    m = re.match(r"^(https?://[^/]+)", url)
    origin = m.group(1) if m else "https://example.org"
    return f"{origin}/item/sample123"


def evaluate_config() -> dict:
    """离线配置完整性检查：apis.yaml 存活率、sites.yaml 正则可编译、aliases.yaml 结构合法。"""
    failures: list[str] = []
    checks = 0

    def check(name: str, cond: bool, detail: str = "") -> None:
        nonlocal checks
        checks += 1
        if not cond:
            failures.append(f"{name}: {detail}" if detail else name)

    apis = load_apis()
    check("apis_non_empty", bool(apis), "config/apis.yaml returned no enabled APIs")
    for api in apis:
        name = str(api.get("name") or "unknown")
        sample = _sample_api_url(api)
        res = build_resources([RawHit(source=f"api:{name}", kind="api", url=sample, title=name)])
        check(
            f"api_survives:{name}",
            len(res) == 1 and res[0].pan_type is PanType.DIRECT,
            f"url={sample!r} res={res!r}",
        )

    catalog = load_catalog()
    for entry in catalog:
        if not entry.result_re:
            continue
        try:
            re.compile(entry.result_re)
            ok, err = True, ""
        except re.error as exc:
            ok, err = False, str(exc)
        check(f"site_regex:{entry.name or entry.host}", ok, err)

    aliases = alias_config()
    check("aliases_non_empty", bool(aliases), "config/aliases.yaml is empty")
    for key, spec in aliases.items():
        if isinstance(spec, dict):
            targets = spec.get("targets") or []
        elif isinstance(spec, (list, tuple)):
            targets = list(spec)
        elif isinstance(spec, str):
            targets = [spec]
        else:
            targets = []
        check(f"alias_valid:{key}", bool(targets), f"spec={spec!r}")

    return {
        "passed": checks - len(failures),
        "total": checks,
        "failures": failures,
        "gate": not failures,
    }


def run_suites(suite: str = "all", fixture: Path | None = None) -> dict:
    """按 --suite 选择运行全部或单个离线门禁套件。"""
    if suite == "ranking":
        return evaluate(fixture)
    if suite == "extract":
        res = evaluate_extract()
        return {"summary": {"suite": "extract", "gate": res["gate"]}, "suites": {"extract": res}}
    if suite == "routing":
        res = evaluate_routing()
        return {"summary": {"suite": "routing", "gate": res["gate"]}, "suites": {"routing": res}}
    if suite == "config":
        res = evaluate_config()
        return {"summary": {"suite": "config", "gate": res["gate"]}, "suites": {"config": res}}

    ranking = evaluate(fixture)
    suites = {
        "ranking": ranking["summary"],
        "extract": evaluate_extract(),
        "routing": evaluate_routing(),
        "config": evaluate_config(),
    }
    summary = dict(ranking["summary"])
    summary["suites_passed"] = sum(1 for s in suites.values() if s["gate"])
    summary["suites_total"] = len(suites)
    summary["gate"] = all(s["gate"] for s in suites.values())
    return {"summary": summary, "results": ranking["results"], "suites": suites}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gate", action="store_true")
    parser.add_argument(
        "--suite",
        choices=("all", "ranking", "extract", "routing", "config"),
        default="all",
    )
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    report = run_suites(args.suite)
    if args.output:
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if args.gate and not report["summary"]["gate"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
