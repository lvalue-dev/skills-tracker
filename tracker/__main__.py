"""일일 실행: 수집 → 읽기 전용 가져오기 → 정적 테스트 → 스냅샷/리포트 저장.

    python -m tracker [--date YYYY-MM-DD] [--skip-pdf] [--render-only]
"""
from __future__ import annotations

import argparse
import datetime as dt
import glob
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from zoneinfo import ZoneInfo

from . import checks, collect, fetch, guide, highlights, report, summarize

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_previous(data_dir: str, date: str) -> dict | None:
    earlier = sorted(p for p in glob.glob(os.path.join(data_dir, "*.json"))
                     if os.path.basename(p)[:-5] < date)
    if not earlier:
        return None
    with open(earlier[-1], encoding="utf-8") as fh:
        return json.load(fh)


def apply_history(top: list[dict], pool: list[dict], previous: dict | None) -> list[dict]:
    """전일 스냅샷과 비교해 스타 증감·순위 변동·급상승 목록을 채운다."""
    if not previous:
        for entry in top:
            entry.update(stars_delta=None, prev_rank=None, is_new=False)
        return []
    prev_stars = {r["full_name"]: r["stars"] for r in previous.get("pool", [])}
    prev_rank = {e["full_name"]: e["rank"] for e in previous.get("top", [])}
    for entry in top:
        name = entry["full_name"]
        entry["stars_delta"] = entry["stars"] - prev_stars[name] if name in prev_stars else None
        entry["prev_rank"] = prev_rank.get(name)
        entry["is_new"] = name not in prev_rank
    rising = [{"full_name": r["full_name"], "stars": r["stars"],
               "delta": r["stars"] - prev_stars[r["full_name"]], "description": r["description"]}
              for r in pool if r["full_name"] in prev_stars]
    rising = [r for r in rising if r["delta"] > 0]
    rising.sort(key=lambda r: (-r["delta"], r["full_name"]))
    return rising[:10]


def apply_pool_ranks(rising: list[dict], pool: list[dict], previous: dict | None,
                     limit: int = 10) -> list[dict]:
    """후보 풀(스타 내림차순) 순위를 전일과 비교한다.

    급상승 항목에 오늘·전일 순위를 채우고, 순위가 오른 레포를 상승 폭 순으로 돌려준다.
    pool 항목은 full_name·stars 만 있으면 되므로 저장된 스냅샷으로도 다시 계산할 수 있다.
    """
    if not previous:
        return []
    rank = {r["full_name"]: i + 1 for i, r in enumerate(pool)}
    prev_pool = previous.get("pool", [])
    prev_rank = {r["full_name"]: i + 1 for i, r in enumerate(prev_pool)}
    prev_stars = {r["full_name"]: r["stars"] for r in prev_pool}
    for entry in rising:
        entry["rank"] = rank.get(entry["full_name"])
        entry["prev_rank"] = prev_rank.get(entry["full_name"])
    climbers = [{"full_name": r["full_name"], "stars": r["stars"], "description": r.get("description", ""),
                 "delta": r["stars"] - prev_stars[r["full_name"]],
                 "rank": rank[r["full_name"]], "prev_rank": prev_rank[r["full_name"]]}
                for r in pool if prev_rank.get(r["full_name"], 0) > rank[r["full_name"]]]
    climbers.sort(key=lambda c: (c["rank"] - c["prev_rank"], c["rank"]))
    return climbers[:limit]


def _summarizer():
    if summarize.enabled():  # 선택: 사람이 쓴 요약이 없는 레포의 한글 요약 (LLM_API_KEY 가 있을 때만)
        return summarize.Summarizer(os.path.join(ROOT, "data", ".cache", "notes_auto.json"))
    return None


def test_repo(repo: dict, workdir: str, limits: dict, summarizer) -> tuple[dict | None, str | None]:
    """레포 하나를 읽기 전용으로 가져와 정적 테스트한다. (결과, 제외 사유) 중 하나만 채워진다."""
    name = repo["full_name"]
    dest = os.path.join(workdir, name.replace("/", "__"))
    print(f"[test] {name} (★{repo['stars']:,})", file=sys.stderr)
    try:
        fetched = fetch.fetch_repo(name, dest, limits)
        if not fetched["skill_dirs"]:
            return None, "SKILL.md 없음 (스킬 묶음이 아닌 도구·목록 레포)"
        result = checks.analyze_repo(dest, fetched, limits)
        try:
            result["guide"] = guide.build_guide(dest, fetched, repo, limits, summarizer)
        except Exception as exc:  # 활용 가이드는 부가 정보 — 실패해도 리포트는 만든다
            print(f"[guide] {name}: {type(exc).__name__}: {exc}", file=sys.stderr)
            result["guide"] = None
        result["commit"] = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=dest, capture_output=True, text=True,
            env=fetch.safe_env()).stdout.strip()
    except fetch.FetchError as exc:
        return None, f"가져오기 실패: {exc}"
    finally:
        shutil.rmtree(dest, ignore_errors=True)
    result["issue_summary"] = report.summarize_issues(result["issues"])
    result["flag_summary"] = report.summarize_flags(result["flags"])
    result["issues"] = result["issues"][:40]
    result["flags"] = result["flags"][:40]
    clean_first = sorted(result["skills"], key=lambda s: (s["errors"] > 0, not s["description"]))
    result["skills"] = clean_first[:40]
    return result, None


def test_candidates(pool: list[dict], cfg: dict) -> tuple[list[dict], list[dict]]:
    """스타 순으로 내려가며 SKILL.md 를 가진 레포 top_n 개를 테스트한다."""
    top, excluded = [], []
    summarizer = _summarizer()
    workdir = tempfile.mkdtemp(prefix="skills-tracker-")
    try:
        for checked, repo in enumerate(pool[: cfg["max_candidates_checked"]]):
            if len(top) >= cfg["top_n"]:
                break
            if checked:
                time.sleep(cfg["seconds_between_clones"])
            result, reason = test_repo(repo, workdir, cfg["limits"], summarizer)
            if result is None:
                excluded.append({"full_name": repo["full_name"], "stars": repo["stars"], "reason": reason})
                continue
            top.append({**repo, "rank": len(top) + 1, "test": result})
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    return top, excluded


def refresh_hand_notes(snapshot: dict) -> None:
    """스냅샷 이후에 추가·수정된 사람 요약(notes_ko.json)을 다시 렌더링할 때 반영한다."""
    for entry in snapshot.get("top", []) + snapshot.get("watch", []):
        g = (entry.get("test") or {}).get("guide")
        note = guide.note_for(entry["full_name"]) if g else None
        if note:
            g["note"] = note


def previous_stars(previous: dict | None) -> dict[str, int]:
    if not previous:
        return {}
    stars = {r["full_name"]: r["stars"] for r in previous.get("pool", [])}
    stars.update({w["full_name"]: w["stars"] for w in previous.get("watch", []) if w.get("stars") is not None})
    return stars


def test_watchlist(cfg: dict, top: list[dict], previous: dict | None) -> list[dict]:
    """순위와 상관없이 매일 따라가는 관심 레포 (config.json 의 watchlist)."""
    items = cfg.get("watchlist") or []
    if not items:
        return []
    why = {i["repo"].lower(): i.get("why", "") for i in items}
    in_top = {e["full_name"].lower(): e for e in top}
    names = [i["repo"] for i in items if i["repo"].lower() not in in_top]
    watch = [{"full_name": e["full_name"], "in_top": e["rank"], "why": why[e["full_name"].lower()]}
             for e in top if e["full_name"].lower() in why]
    if not names:
        return watch
    repos, missing = collect.fetch_repos(names, cfg)
    prev_stars = previous_stars(previous)
    prev_watch = {w["full_name"] for w in (previous or {}).get("watch", [])}
    summarizer = _summarizer()
    workdir = tempfile.mkdtemp(prefix="skills-tracker-watch-")
    try:
        for i, repo in enumerate(repos):
            if i:
                time.sleep(cfg["seconds_between_clones"])
            result, reason = test_repo(repo, workdir, cfg["limits"], summarizer)
            name = repo["full_name"]
            entry = {**repo, "rank": None, "rank_label": "관심", "why": why.get(name.lower(), ""),
                     "stars_delta": repo["stars"] - prev_stars[name] if name in prev_stars else None,
                     "prev_rank": None, "is_new": False, "watch_new": bool(previous) and name not in prev_watch}
            if result is None:
                entry["error"] = reason
            else:
                entry["test"] = result
            watch.append(entry)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    watch += [{"full_name": n, "why": why[n.lower()], "error": "GitHub 검색에서 찾지 못함 (이름 변경·삭제·비공개?)"}
              for n in missing]
    return watch


def write_index(reports_dir: str, data_dir: str | None = None) -> None:
    """날짜별 목록: GitHub 에서 보는 README.md 와 웹으로 보는 index.html."""
    dates = sorted((os.path.basename(p)[:-4] for p in glob.glob(os.path.join(reports_dir, "*.pdf"))),
                   reverse=True)
    lines = ["# 일자별 리포트", "", "| 날짜 | PDF | Markdown | 웹 |", "|---|---|---|---|"]
    lines += [f"| {d} | [{d}.pdf]({d}.pdf) | [{d}.md]({d}.md) | [{d}.html]({d}.html) |" for d in dates]
    with open(os.path.join(reports_dir, "README.md"), "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    entries = []
    for d in dates:
        entry = {"date": d}
        try:
            with open(os.path.join(data_dir or "", f"{d}.json"), encoding="utf-8") as fh:
                snap = json.load(fh)
            entry.update(top1=snap["top"][0]["full_name"] if snap.get("top") else None,
                         avg=report.overview(snap)["avg"] if snap.get("top") else None,
                         headline=report.headline(snap))
        except (OSError, ValueError, KeyError):
            pass
        entries.append(entry)
    with open(os.path.join(reports_dir, "index.html"), "w", encoding="utf-8") as fh:
        fh.write(report.build_index(entries))


def write_reports(snapshot: dict, reports_dir: str, skip_pdf: bool, data_dir: str | None = None) -> None:
    date = snapshot["date"]
    html = report.build_html(snapshot)
    with open(os.path.join(reports_dir, f"{date}.md"), "w", encoding="utf-8") as fh:
        fh.write(report.build_markdown(snapshot))
    with open(os.path.join(reports_dir, f"{date}.html"), "w", encoding="utf-8") as fh:
        fh.write(html)
    if not skip_pdf:
        report.html_to_pdf(html, os.path.join(reports_dir, f"{date}.pdf"))
    write_index(reports_dir, data_dir)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", help="리포트 날짜 (기본: 설정 시간대의 오늘)")
    parser.add_argument("--skip-pdf", action="store_true")
    parser.add_argument("--watch-only", action="store_true",
                        help="저장된 data/<날짜>.json 에 관심 레포(watchlist)만 다시 검사해 넣고 리포트를 다시 만든다")
    parser.add_argument("--render-only", action="store_true",
                        help="네트워크 접근 없이 저장된 data/<날짜>.json 으로 리포트만 다시 만든다")
    args = parser.parse_args()

    with open(os.path.join(ROOT, "config.json"), encoding="utf-8") as fh:
        cfg = json.load(fh)
    now = dt.datetime.now(ZoneInfo(cfg["timezone"]))
    date = args.date or now.strftime("%Y-%m-%d")
    data_dir, reports_dir = os.path.join(ROOT, "data"), os.path.join(ROOT, "reports")
    os.makedirs(data_dir, exist_ok=True)
    os.makedirs(reports_dir, exist_ok=True)

    if args.render_only or args.watch_only:
        path = os.path.join(data_dir, f"{date}.json")
        with open(path, encoding="utf-8") as fh:
            snapshot = json.load(fh)
        previous = load_previous(data_dir, date)
        if args.watch_only:
            snapshot["watch"] = test_watchlist(cfg, snapshot["top"], previous)
        refresh_hand_notes(snapshot)
        if "climbers" not in snapshot:  # 순위 비교가 없던 시절의 스냅샷은 저장된 풀로 채운다
            snapshot["climbers"] = apply_pool_ranks(snapshot.get("rising", []), snapshot["pool"], previous)
        snapshot["highlights"] = highlights.build(snapshot, previous)  # 요약은 현재 코드 기준으로 다시 만든다
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(snapshot, fh, ensure_ascii=False, indent=1)
        write_reports(snapshot, reports_dir, args.skip_pdf, data_dir)
        return 0

    pool, failures = collect.collect_pool(cfg)
    top, excluded = test_candidates(pool, cfg)
    if not top:
        print("테스트 가능한 스킬 레포를 찾지 못했습니다.", file=sys.stderr)
        return 1
    previous = load_previous(data_dir, date)
    rising = apply_history(top, pool, previous)
    climbers = apply_pool_ranks(rising, pool, previous)
    watch = test_watchlist(cfg, top, previous)

    snapshot = {
        "date": date, "generated_at": now.strftime("%Y-%m-%d %H:%M"), "timezone": cfg["timezone"],
        "previous_date": previous["date"] if previous else None,
        "pool_size": len(pool), "search_failures": failures, "guide_meta": {**guide.meta(), "llm_model": summarize.model_name()},
        "top": top, "watch": watch, "rising": rising, "climbers": climbers, "excluded": excluded,
        "pool": [{"full_name": r["full_name"], "stars": r["stars"],
                  "description": (r.get("description") or "")[:160]} for r in pool],
    }
    snapshot["highlights"] = highlights.build(snapshot, previous)
    with open(os.path.join(data_dir, f"{date}.json"), "w", encoding="utf-8") as fh:
        json.dump(snapshot, fh, ensure_ascii=False, indent=1)
    write_reports(snapshot, reports_dir, args.skip_pdf, data_dir)
    print(f"[done] {date}: top {len(top)}, excluded {len(excluded)}, pool {len(pool)}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
