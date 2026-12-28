#!/usr/bin/env python3
"""Fetch GitHub repo star snapshots and regenerate the StarScope weekly rank README."""

from __future__ import annotations

import concurrent.futures
import http.client
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SNAPSHOT_DIR = ROOT / "data" / "snapshots"
META_PATH = ROOT / "data" / "meta.json"
README_PATH = ROOT / "README.md"

TOP_N = 20
TOP_HIGHLIGHT = 3
MAX_TRACKED = 600
MAX_STALE_REFRESH = 600
UNAUTH_MAX_STALE_REFRESH = 20
STALE_WORKERS = 5

USER_AGENT = "StarScope-rank-bot/1.0"


class GitHubHTTPError(RuntimeError):
    """HTTP error raised by GitHub API calls with preserved status code."""

    def __init__(self, status_code: int, url: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.url = url


def token() -> str:
    return os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or ""


def api_request(url: str, retries: int = 5) -> Any:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": USER_AGENT,
        "X-GitHub-Api-Version": "2022-11-28",
    }
    t = token()
    if t:
        headers["Authorization"] = f"Bearer {t}"

    last_err: Exception | None = None
    for attempt in range(1, retries + 1):
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=90) as resp:
                raw = resp.read()
                remaining = resp.headers.get("X-RateLimit-Remaining")
                reset = resp.headers.get("X-RateLimit-Reset")
                data = json.loads(raw.decode("utf-8"))
            if remaining is not None and int(remaining) == 0 and reset:
                wait = max(1, int(reset) - int(time.time()) + 1)
                print(f"rate limit exhausted, sleeping {min(wait, 90)}s", file=sys.stderr)
                time.sleep(min(wait, 90))
            elif remaining is not None and int(remaining) < 3:
                time.sleep(2)
            return data
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="replace")
            msg = f"HTTP {e.code} for {url}: {body[:300]}"
            if e.code in (403, 429, 502, 503) and attempt < retries:
                retry_after = e.headers.get("Retry-After")
                remaining = e.headers.get("X-RateLimit-Remaining")
                reset = e.headers.get("X-RateLimit-Reset")
                if retry_after and retry_after.isdigit():
                    sleep_s = max(1, min(90, int(retry_after)))
                elif remaining == "0" and reset and reset.isdigit():
                    sleep_s = max(1, min(90, int(reset) - int(time.time()) + 1))
                else:
                    sleep_s = min(60, 5 * attempt)
                print(f"HTTP {e.code}, retry in {sleep_s}s", file=sys.stderr)
                time.sleep(sleep_s)
                last_err = GitHubHTTPError(e.code, url, msg)
                continue
            raise GitHubHTTPError(e.code, url, msg) from e
        except (
            TimeoutError,
            urllib.error.URLError,
            ConnectionError,
            OSError,
            http.client.IncompleteRead,
            http.client.RemoteDisconnected,
        ) as e:
            last_err = e
            if attempt < retries:
                sleep_s = min(30, 3 * attempt)
                print(f"network error ({e}), retry in {sleep_s}s", file=sys.stderr)
                time.sleep(sleep_s)
                continue
            raise
    if isinstance(last_err, GitHubHTTPError):
        raise last_err
    raise RuntimeError(f"failed after retries: {url}: {last_err}")


def search_repos(
    query: str,
    *,
    sort: str = "stars",
    per_page: int = 50,
    pages: int = 1,
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for page in range(1, pages + 1):
        params = urllib.parse.urlencode(
            {
                "q": query,
                "sort": sort,
                "order": "desc",
                "per_page": per_page,
                "page": page,
            }
        )
        url = f"https://api.github.com/search/repositories?{params}"
        data = api_request(url)
        batch = data.get("items") or []
        items.extend(batch)
        if len(batch) < per_page:
            break
        time.sleep(2)
    return items


def normalize_repo(item: dict[str, Any]) -> dict[str, Any]:
    full_name = item["full_name"]
    return {
        "full_name": full_name,
        "html_url": item.get("html_url") or f"https://github.com/{full_name}",
        "description": " ".join((item.get("description") or "").split()),
        "stars": int(item.get("stargazers_count") or 0),
        "created_at": (item.get("created_at") or "")[:10],
        "language": item.get("language") or "",
    }


def search_candidates(today: date) -> dict[str, dict[str, Any]]:
    d3 = (today - timedelta(days=3)).isoformat()
    d7 = (today - timedelta(days=7)).isoformat()
    d30 = (today - timedelta(days=30)).isoformat()
    d90 = (today - timedelta(days=90)).isoformat()
    queries = [
        ("stars:>20000", "stars", 50),
        (f"stars:5000..50000 pushed:>{d7}", "stars", 50),
        (f"stars:1000..5000 pushed:>{d7}", "stars", 50),
        (f"stars:>200 created:>{d90}", "stars", 50),
        (f"stars:>100 created:>{d30}", "stars", 50),
        (f"stars:>50 created:>{d7}", "stars", 50),
        (f"stars:>500 pushed:>{d3}", "updated", 30),
    ]
    repos: dict[str, dict[str, Any]] = {}
    for q, sort, per_page in queries:
        print(f"search ({sort}, {per_page}): {q}")
        for item in search_repos(q, sort=sort, per_page=per_page, pages=1):
            repo = normalize_repo(item)
            repos[repo["full_name"]] = repo
        time.sleep(2.5)
    return repos


def parse_iso_date(text: str) -> date | None:
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def nearest_snapshot_on_or_before(target: date) -> tuple[date, dict[str, Any]] | None:
    candidates: list[tuple[date, Path]] = []
    if not SNAPSHOT_DIR.exists():
        return None
    for path in SNAPSHOT_DIR.glob("*.json"):
        try:
            d = date.fromisoformat(path.stem)
        except ValueError:
            continue
        if d <= target:
            candidates.append((d, path))
    candidates.sort(key=lambda item: item[0], reverse=True)
    for d, path in candidates:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            print(f"warn: ignoring unreadable snapshot {path.name}: {e}", file=sys.stderr)
            continue
        if isinstance(data, dict):
            return (d, data)
    return None


def load_previous_repos(today: date) -> dict[str, dict[str, Any]]:
    """Load only the latest snapshot strictly before today to avoid resurrecting pruned repos."""
    prev = nearest_snapshot_on_or_before(today - timedelta(days=1))
    if not prev:
        return {}
    _, snap = prev
    repos: dict[str, dict[str, Any]] = {}
    for full_name, row in (snap.get("repos") or {}).items():
        repos[full_name] = {
            "full_name": full_name,
            "html_url": row.get("html_url") or f"https://github.com/{full_name}",
            "description": " ".join((row.get("description") or "").split()),
            "stars": int(row.get("stars") or 0),
            "created_at": row.get("created_at") or "",
            "language": row.get("language") or "",
        }
    return repos


def _fetch_repo(full_name: str) -> tuple[str, dict[str, Any] | None, Exception | None]:
    url = f"https://api.github.com/repos/{full_name}"
    try:
        return (full_name, api_request(url), None)
    except Exception as e:
        return (full_name, None, e)


def refresh_stale(repos: dict[str, dict[str, Any]], fresh_names: set[str]) -> dict[str, str]:
    """Refresh stale repos, prune 404/410/451 zombies, and track renames."""
    has_token = bool(token())
    limit = MAX_STALE_REFRESH if has_token else UNAUTH_MAX_STALE_REFRESH
    stale = [name for name in repos if name not in fresh_names][:limit]
    renamed_to_old: dict[str, str] = {}
    if not stale:
        return renamed_to_old

    if has_token and STALE_WORKERS > 1:
        with concurrent.futures.ThreadPoolExecutor(max_workers=STALE_WORKERS) as executor:
            results = list(executor.map(_fetch_repo, stale))
    else:
        results = [_fetch_repo(name) for name in stale]

    for old_name, item, err in results:
        if err is not None:
            if isinstance(err, GitHubHTTPError) and err.status_code in (404, 410, 451):
                repos.pop(old_name, None)
                print(f"prune {old_name} (HTTP {err.status_code})", file=sys.stderr)
            else:
                print(f"skip {old_name}: {err}", file=sys.stderr)
            continue
        if item is None:
            continue
        normalized = normalize_repo(item)
        new_name = normalized["full_name"]
        if new_name != old_name:
            repos.pop(old_name, None)
            renamed_to_old[new_name] = old_name
            print(f"rename {old_name} -> {new_name}", file=sys.stderr)
        repos[new_name] = normalized

    return renamed_to_old


def pick_baseline(today: date, days: int) -> tuple[date, dict[str, Any]] | None:
    """Prefer ~N days ago; otherwise fall back to the newest snapshot strictly before today."""
    preferred = nearest_snapshot_on_or_before(today - timedelta(days=days))
    if preferred and preferred[0] < today:
        return preferred
    return nearest_snapshot_on_or_before(today - timedelta(days=1))


def format_stars(n: int) -> str:
    if n >= 1000:
        val = n / 1000
        text = f"{val:.1f}".rstrip("0").rstrip(".")
        return f"{text}k"
    return str(n)


def format_growth(value: int | None, *, missing_label: str = "暂无基线", with_star: bool = False) -> str:
    if value is None:
        return missing_label
    return f"{value}⭐" if with_star else f"🔺{value}"


def growth_vs(
    repos_today: dict[str, dict[str, Any]],
    snap: tuple[date, dict[str, Any]] | None,
    renamed_to_old: dict[str, str] | None = None,
) -> dict[str, int | None]:
    if snap is None:
        return {name: None for name in repos_today}
    snap_date, snap_data = snap
    old_repos = snap_data.get("repos") or {}
    out: dict[str, int | None] = {}
    for name, row in repos_today.items():
        old = old_repos.get(name)
        if old is None and renamed_to_old and name in renamed_to_old:
            old = old_repos.get(renamed_to_old[name])
        if old is not None:
            out[name] = max(0, row["stars"] - int(old.get("stars") or 0))
        else:
            created = parse_iso_date(row.get("created_at") or "")
            if created is not None and created >= snap_date:
                # Created on or after baseline snapshot: started at 0 stars.
                out[name] = row["stars"]
            else:
                out[name] = None
    return out


def build_ranking(
    repos: dict[str, dict[str, Any]],
    week_growth: dict[str, int | None],
    month_growth: dict[str, int | None],
) -> list[dict[str, Any]]:
    rows = []
    for name, repo in repos.items():
        rows.append(
            {
                **repo,
                "week_growth": week_growth.get(name),
                "month_growth": month_growth.get(name),
            }
        )
    rows.sort(
        key=lambda r: (
            r["week_growth"] if r["week_growth"] is not None else -1,
            r["stars"],
        ),
        reverse=True,
    )
    return rows


def render_readme(
    today: date,
    week_start: date,
    rows: list[dict[str, Any]],
    note: str,
) -> str:
    top = rows[:TOP_N]
    best = top[0]["full_name"].split("/")[-1] if top else "—"
    lines: list[str] = [
        f"## {today.isoformat()} 本周最佳开源项目🔝:{best}",
        "",
        "> 个人视野雷达：按近 7 日 Star 增长自动更新（GitHub Actions）",
        "",
        f"> 🏆{today.strftime('%Y.%m.%d')}周榜最佳项目前{min(TOP_HIGHLIGHT, len(top))}名",
        "",
    ]

    for i, row in enumerate(top[:TOP_HIGHLIGHT], 1):
        desc = row["description"] or "暂无描述"
        wg_text = format_growth(row["week_growth"], missing_label="暂无基线", with_star=True)
        lines.extend(
            [
                f"* **榜单增长：第{i}名：{row['full_name']}**",
                f"    * 开源地址：<{row['html_url']}>",
                f"    * 📅 开源时间：{row['created_at'] or '—'}",
                f"    * ⭐ 总星标数量：{row['stars']}⭐",
                f"    * 🔺 近 7 日 Star 增长：{wg_text}",
                f"    * 📝 项目描述：{desc}",
                "",
            ]
        )

    lines.extend(
        [
            f"## {week_start.strftime('%Y.%m.%d')}-{today.strftime('%Y.%m.%d')} 周榜排行",
            "",
            "| 排名 | 项目名 | Star⭐ | 近 7 日增长 |",
            "| -- | --- | --- | --- |",
        ]
    )
    for i, row in enumerate(top, 1):
        link = f"[{row['full_name']}]({row['html_url']})"
        wg_cell = format_growth(row["week_growth"], missing_label="—", with_star=False)
        lines.append(
            f"| {i} | {link} | {format_stars(row['stars'])} | {wg_cell} |"
        )

    lines.extend(
        [
            "",
            f"**注**: {note}",
            "",
            f"## {week_start.strftime('%Y.%m.%d')}-{today.strftime('%Y.%m.%d')} 周榜项目详情",
            "",
        ]
    )

    for i, row in enumerate(top, 1):
        wg_text = format_growth(row["week_growth"], missing_label="暂无基线", with_star=True)
        mg_text = format_growth(row["month_growth"], missing_label="暂无30日基线", with_star=True)
        lines.extend(
            [
                f"### {i}. <{row['html_url']}>",
                "",
                f"* ⭐ 总星标数量：{format_stars(row['stars'])}",
                f"* 🔺 近 7 日增长：{wg_text}",
                f"* 🔺 近 30 日增长：{mg_text}",
                f"* 📅 开源时间：{row['created_at'] or '—'}",
                f"* 📝 项目描述：{row['description'] or '暂无描述'}",
                "",
            ]
        )

    lines.extend(
        [
            "---",
            "",
            "由 [StarScope](.) 自动生成 · 数据来自 GitHub API · [使用说明](docs/SETUP.md)",
            "",
        ]
    )
    return "\n".join(lines)


def save_snapshot(today: date, repos: dict[str, dict[str, Any]]) -> None:
    SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
    payload = {
        "date": today.isoformat(),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "count": len(repos),
        "repos": repos,
    }
    (SNAPSHOT_DIR / f"{today.isoformat()}.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    cutoff = today - timedelta(days=60)
    for old in SNAPSHOT_DIR.glob("*.json"):
        try:
            d = date.fromisoformat(old.stem)
        except ValueError:
            continue
        if d < cutoff:
            old.unlink(missing_ok=True)


def trim_repos(
    repos: dict[str, dict[str, Any]],
    *,
    protected: set[str],
    week_growth: dict[str, int | None],
) -> dict[str, dict[str, Any]]:
    def growth_key(name: str) -> tuple[int, int]:
        g = week_growth.get(name)
        return (g if g is not None else -1, int(repos[name].get("stars") or 0))

    if len(repos) <= MAX_TRACKED:
        kept_names = sorted(repos.keys(), key=lambda n: int(repos[n].get("stars") or 0), reverse=True)
        return {name: repos[name] for name in kept_names}

    protected_names = [name for name in repos if name in protected]
    if len(protected_names) >= MAX_TRACKED:
        protected_names.sort(key=growth_key, reverse=True)
        kept_names = protected_names[:MAX_TRACKED]
    else:
        others = [name for name in repos if name not in protected]
        others.sort(key=growth_key, reverse=True)
        kept_names = protected_names + others[: MAX_TRACKED - len(protected_names)]

    kept_names.sort(key=lambda n: int(repos[n].get("stars") or 0), reverse=True)
    return {name: repos[name] for name in kept_names}


def main() -> int:
    today = datetime.now(timezone.utc).date()
    week_start = today - timedelta(days=6)
    print(f"updating StarScope rank for {today.isoformat()}")

    fresh = search_candidates(today)
    previous = load_previous_repos(today)
    repos = {**previous, **fresh}
    renamed_to_old = refresh_stale(repos, set(fresh.keys()))

    # Compare against historical snapshots before overwriting today
    week_snap = pick_baseline(today, 7)
    month_snap = pick_baseline(today, 30)

    week_growth = growth_vs(repos, week_snap, renamed_to_old)
    month_growth = growth_vs(repos, month_snap, renamed_to_old)

    repos = trim_repos(repos, protected=set(fresh.keys()), week_growth=week_growth)
    week_growth = {name: week_growth.get(name) for name in repos}
    month_growth = {name: month_growth.get(name) for name in repos}

    save_snapshot(today, repos)

    rows = build_ranking(repos, week_growth, month_growth)

    if week_snap:
        age = (today - week_snap[0]).days
        if age >= 6:
            note = (
                f"周增长对比快照日期：{week_snap[0].isoformat()}（约 {age} 天前）；"
                f"候选库约 {len(repos)} 个；每天 UTC 00:17（北京时间 08:17）自动更新。"
            )
        else:
            note = (
                f"历史不足 7 天，当前增长对比快照：{week_snap[0].isoformat()}（{age} 天前观测增量）；"
                f"连续运行约一周后即为完整周榜。候选库约 {len(repos)} 个。"
            )
    else:
        note = (
            "尚无可用历史快照，周增长暂为暂无基线。"
            "连续运行数天后即可看到真实飙升榜；也可在 Actions 里手动 Run workflow。"
        )

    README_PATH.write_text(
        render_readme(today, week_start, rows, note),
        encoding="utf-8",
    )

    META_PATH.parent.mkdir(parents=True, exist_ok=True)
    META_PATH.write_text(
        json.dumps(
            {
                "last_update": today.isoformat(),
                "repo_count": len(repos),
                "week_snapshot": week_snap[0].isoformat() if week_snap else None,
                "month_snapshot": month_snap[0].isoformat() if month_snap else None,
                "top": [
                    {
                        "rank": i,
                        "full_name": r["full_name"],
                        "stars": r["stars"],
                        "week_growth": r["week_growth"],
                    }
                    for i, r in enumerate(rows[:TOP_N], 1)
                ],
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    print(f"wrote {README_PATH} with top {min(TOP_N, len(rows))} repos (tracked={len(repos)})")
    if rows:
        wg = rows[0]["week_growth"]
        wg_str = f"+{wg}" if wg is not None else "n/a"
        print(f"#1 {rows[0]['full_name']} stars={rows[0]['stars']} week={wg_str}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
