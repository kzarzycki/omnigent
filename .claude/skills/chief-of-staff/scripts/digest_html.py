"""Self-contained interactive HTML Morning Digest renderer and fork-vs-upstream health collector.

Invoked by ``decisions.py digest --html`` (or ``--format html``). Produces a zero-CDN,
dark/light responsive HTML executive report with KPI cards, a Needs You table,
config-driven Fork vs. Upstream Health (``digest.forks``), inline SVG charts,
project filter tabs, live search, and collapsible decision cards, scrubbed with
``dashboard.redact`` and token-secret patterns.
"""

from __future__ import annotations

import html
import json
import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

# Matches factory.py's SECRET pattern so token-looking strings never appear in generated HTML.
SECRET = re.compile(r"\b(gh[pousr]_|github_pat_|sk-|xox[bpa]-|eyJ|AKIA)[A-Za-z0-9_\-.]{8,}")
GH_URL_RE = re.compile(r"https://github\.com/([\w.-]+/[\w.-]+)(?:/(?:issues|pull)/(\d+))?")
URL_RE = re.compile(r"https?://[^\s<>\"')]+")
REPO_REF_RE = re.compile(r"\b([\w.-]+/[\w.-]+)#\d+\b")

DEFAULT_TARGET_LAG_DAYS = 3.0
KIND_ORDER = ("policy", "delegated_go", "exception", "ops")
KIND_LABELS = {
    "policy": "Policy",
    "delegated_go": "Delegated Go",
    "exception": "Exceptions",
    "ops": "Ops",
}
KIND_PILL_CLASSES = {
    "policy": "p-info",
    "delegated_go": "p-warn",
    "exception": "p-bad",
    "ops": "p-good",
}


@dataclass
class ForkHealth:
    repo: str
    branch: str
    upstream: str
    upstream_branch: str
    target_lag_days: float
    commits_behind: int | None
    commits_ahead: int | None
    merge_base_date: str | None
    lag_days: float | None
    status: str  # "healthy" | "warning" | "unhealthy"
    label: str  # "Healthy" | "Warning" | "Unhealthy"
    reason: str
    compare_url: str
    pr_url: str
    sync_url: str = ""
    sync_status: str = ""


def build_scrubber(redact_patterns: list[str] | None = None) -> Callable[[str], str]:
    """Return a function that scrubs SECRET tokens and configured dashboard.redact regexes."""
    words = [w for w in (redact_patterns or []) if isinstance(w, str) and w.strip()]
    private_re = re.compile(r"\b(" + "|".join(words) + r")\b", re.IGNORECASE) if words else None

    def _scrub(text: str) -> str:
        t = SECRET.sub("[redacted]", text or "")
        return private_re.sub("[private]", t) if private_re else t

    return _scrub


def _parse_iso(ts_str: str | None) -> datetime | None:
    if not ts_str or not isinstance(ts_str, str):
        return None
    s = ts_str.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
    except ValueError:
        return None


def _split_owner(full_repo: str) -> tuple[str, str]:
    owner, _, name = (full_repo or "").partition("/")
    return owner.strip(), name.strip()


def fetch_fork_compare(fork_cfg: dict[str, Any]) -> dict[str, Any]:
    """Query GitHub compare API for ``repos/<upstream>/compare/<fork_owner>:<branch>...<upstream_branch>``."""
    repo = str(fork_cfg["repo"]).strip()
    branch = str(fork_cfg["branch"]).strip()
    upstream = str(fork_cfg["upstream"]).strip()
    upstream_branch = str(fork_cfg["upstream_branch"]).strip()
    fork_owner, _ = _split_owner(repo)
    if not fork_owner:
        return {"_error": f"invalid fork repo '{repo}' (expected owner/name)"}
    endpoint = f"repos/{upstream}/compare/{fork_owner}:{branch}...{upstream_branch}"
    try:
        proc = subprocess.run(
            ["gh", "api", endpoint],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"_error": f"gh api failed: {exc}"}
    if proc.returncode != 0:
        raw_err = (
            (proc.stderr or "").strip() or (proc.stdout or "").strip() or f"exit {proc.returncode}"
        )
        err = raw_err.splitlines()[0]
        return {"_error": f"GitHub compare failed: {err[:160]}"}
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return {"_error": f"invalid JSON from GitHub compare API: {exc}"}
    if not isinstance(data, dict):
        return {"_error": "unexpected response shape from GitHub compare API"}
    return data


def classify_fork_health(
    fork_cfg: dict[str, Any],
    compare_data: dict[str, Any] | None,
    *,
    now: datetime | None = None,
) -> ForkHealth:
    """Classify a configured fork against upstream into healthy (green), warning (amber), or unhealthy (red)."""
    repo = str(fork_cfg["repo"]).strip()
    branch = str(fork_cfg["branch"]).strip()
    upstream = str(fork_cfg["upstream"]).strip()
    upstream_branch = str(fork_cfg["upstream_branch"]).strip()
    target = float(fork_cfg.get("target_lag_days") or DEFAULT_TARGET_LAG_DAYS)

    fork_owner, _ = _split_owner(repo)
    upstream_owner, _ = _split_owner(upstream)
    default_compare_url = (
        f"https://github.com/{upstream}/compare/{fork_owner}:{branch}...{upstream_branch}"
        if fork_owner
        else f"https://github.com/{upstream}"
    )
    default_pr_url = (
        f"https://github.com/{repo}/compare/{branch}...{upstream_owner}:{upstream_branch}?expand=1"
        if upstream_owner
        else f"https://github.com/{repo}/pulls"
    )

    data = compare_data or {}
    error = data.get("_error") or data.get("error")
    compare_url = str(data.get("html_url") or default_compare_url)
    sync_status = str(data.get("sync_status") or "").strip().lower()
    sync_url = str(data.get("sync_run_url") or data.get("sync_pr_url") or "").strip()
    pr_url = str(data.get("sync_pr_url") or default_pr_url).strip()

    if error:
        return ForkHealth(
            repo=repo,
            branch=branch,
            upstream=upstream,
            upstream_branch=upstream_branch,
            target_lag_days=target,
            commits_behind=None,
            commits_ahead=None,
            merge_base_date=None,
            lag_days=None,
            status="unhealthy",
            label="Unhealthy",
            reason=str(error),
            compare_url=compare_url,
            pr_url=pr_url,
            sync_url=sync_url,
            sync_status=sync_status,
        )

    # In repos/<upstream>/compare/<fork_owner>:<branch>...<upstream_branch>:
    # base = fork branch, head = upstream branch
    # => ahead_by = commits in upstream not yet in fork (commits behind upstream)
    # => behind_by = commits in fork not in upstream (commits ahead on fork)
    commits_behind = int(data.get("ahead_by", 0) or 0)
    commits_ahead = int(data.get("behind_by", 0) or 0)

    mb = data.get("merge_base_commit") or {}
    mb_commit = (mb.get("commit") if isinstance(mb, dict) else None) or {}
    if not isinstance(mb_commit, dict):
        mb_commit = {}
    mb_date = (
        ((mb_commit.get("committer") or {}).get("date"))
        or ((mb_commit.get("author") or {}).get("date"))
        or data.get("merge_base_date")
    )
    now_dt = now or datetime.now(UTC)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=UTC)
    mb_dt = _parse_iso(mb_date)

    if commits_behind == 0:
        lag_days: float | None = 0.0
    elif mb_dt is not None:
        lag_days = round(max(0.0, (now_dt - mb_dt).total_seconds() / 86400.0), 1)
    else:
        lag_days = None

    sync_failed = sync_status in {"failed", "failure", "error", "broken"}
    sync_warn = sync_status in {"warning", "stalled", "pending", "stale"}

    if sync_failed:
        status, label = "unhealthy", "Unhealthy"
        reason = f"Latest sync {sync_status}"
        if commits_behind > 0 and lag_days is not None:
            reason += f"; {commits_behind} commits behind ({lag_days:g}d lag)"
    elif commits_behind > 0 and lag_days is not None and lag_days > target * 2:
        status, label = "unhealthy", "Unhealthy"
        reason = (
            f"{commits_behind} commits behind upstream "
            f"({lag_days:g}d lag exceeds 2x {target:g}d target)"
        )
    elif sync_warn:
        status, label = "warning", "Warning"
        reason = f"Latest sync {sync_status}"
        if commits_behind > 0:
            lag_part = f" ({lag_days:g}d lag)" if lag_days is not None else ""
            reason += f"; {commits_behind} commits behind{lag_part}"
    elif commits_behind > 0 and lag_days is not None and lag_days > target:
        status, label = "warning", "Warning"
        reason = (
            f"{commits_behind} commits behind upstream ({lag_days:g}d lag > {target:g}d target)"
        )
    elif commits_behind > 0 and lag_days is None:
        status, label = "warning", "Warning"
        reason = f"{commits_behind} commits behind upstream (merge-base date unknown)"
    elif commits_behind == 0:
        status, label = "healthy", "Healthy"
        reason = "Up to date with upstream"
    else:
        status, label = "healthy", "Healthy"
        reason = f"{commits_behind} commits behind ({lag_days:g}d lag within {target:g}d target)"

    return ForkHealth(
        repo=repo,
        branch=branch,
        upstream=upstream,
        upstream_branch=upstream_branch,
        target_lag_days=target,
        commits_behind=commits_behind,
        commits_ahead=commits_ahead,
        merge_base_date=mb_date,
        lag_days=lag_days,
        status=status,
        label=label,
        reason=reason,
        compare_url=compare_url,
        pr_url=pr_url,
        sync_url=sync_url,
        sync_status=sync_status,
    )


def collect_forks_health(
    fork_configs: list[dict[str, Any]] | None,
    *,
    fetcher: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    now: datetime | None = None,
) -> list[ForkHealth]:
    """Evaluate all configured ``digest.forks`` entries."""
    if not fork_configs:
        return []
    fn = fetcher or fetch_fork_compare
    out: list[ForkHealth] = []
    for cfg in fork_configs:
        try:
            data = fn(cfg)
        except Exception as exc:  # noqa: BLE001 — keep digest rendering even if one fork fails
            data = {"_error": str(exc)}
        out.append(classify_fork_health(cfg, data, now=now))
    return out


def _esc(text: Any) -> str:
    return html.escape(str(text or ""), quote=True)


def _safe_href(url: str) -> str | None:
    u = (url or "").strip()
    if u.startswith(("https://", "http://")):
        return u
    return None


def _linkify(text: str) -> str:
    """Escape plain text and turn http(s) URLs into safe clickable links."""
    parts: list[str] = []
    pos = 0
    for m in URL_RE.finditer(text or ""):
        parts.append(_esc(text[pos : m.start()]))
        raw_url = m.group(0).rstrip(".,;:)]")
        trailing = m.group(0)[len(raw_url) :]
        if safe := _safe_href(raw_url):
            parts.append(
                f'<a href="{_esc(safe)}" target="_blank" rel="noopener noreferrer">{_esc(raw_url)}</a>'
            )
            parts.append(_esc(trailing))
        else:
            parts.append(_esc(m.group(0)))
        pos = m.end()
    parts.append(_esc((text or "")[pos:]))
    return "".join(parts)


def _infer_project(text: str, ref: str = "", repos_map: dict[str, str] | None = None) -> str:
    """Infer a short project label from GitHub URLs, owner/repo#N refs, or dashboard.repos names."""
    rmap = repos_map or {}
    short_names = list(rmap.values())
    combined = f"{ref} {text}"
    if m := GH_URL_RE.search(combined):
        full = m.group(1)
        return rmap.get(full, full.rsplit("/", 1)[-1])
    if m := REPO_REF_RE.search(combined):
        full = m.group(1)
        return rmap.get(full, full.rsplit("/", 1)[-1])
    low = combined.lower()
    for short in short_names:
        if short and re.search(rf"\b{re.escape(short.lower())}\b", low):
            return short
    return "General"


def _svg_horizontal_bars(
    items: list[tuple[str, float, str, str]],
    *,
    aria_label: str,
    empty_text: str = "No data",
) -> str:
    """Render a compact, zero-CDN inline SVG horizontal bar chart.

    Each item is ``(label, value, display_value, css_color_var)``.
    """
    if not items:
        return f'<div class="muted small">{_esc(empty_text)}</div>'
    max_val = max((v for _, v, _, _ in items), default=1.0) or 1.0
    row_h = 28
    pad_y = 8
    label_w = 132
    bar_max_w = 220
    val_w = 68
    total_w = label_w + bar_max_w + val_w + 16
    total_h = pad_y * 2 + row_h * len(items)
    rows: list[str] = []
    for idx, (lbl, val, disp, color) in enumerate(items):
        y = pad_y + idx * row_h
        w = max(4.0, (val / max_val) * bar_max_w) if val > 0 else 2.0
        short_lbl = lbl if len(lbl) <= 18 else lbl[:17] + "…"
        rows.append(
            f'<g transform="translate(0,{y})">'
            f'<text x="{label_w - 8}" y="17" text-anchor="end" class="svg-lbl">{_esc(short_lbl)}</text>'
            f'<rect x="{label_w}" y="5" width="{bar_max_w}" height="16" rx="4" class="svg-track"/>'
            f'<rect x="{label_w}" y="5" width="{w:.1f}" height="16" rx="4" fill="{_esc(color)}"/>'
            f'<text x="{label_w + bar_max_w + 8}" y="17" class="svg-val">{_esc(disp)}</text>'
            f"</g>"
        )
    return (
        f'<svg class="chart-svg" viewBox="0 0 {total_w} {total_h}" '
        f'role="img" aria-label="{_esc(aria_label)}" preserveAspectRatio="xMidYMid meet">'
        + "".join(rows)
        + "</svg>"
    )


def _render_diff_html(diff_block: str) -> str:
    """Render a fenced unified diff block with color-tinted lines."""
    lines = diff_block.splitlines()
    if lines and lines[0].startswith("```"):
        lines = lines[1:]
    if lines and lines[-1].startswith("```"):
        lines = lines[:-1]
    rendered: list[str] = []
    for ln in lines:
        if ln.startswith("+") and not ln.startswith("+++"):
            cls = "d-add"
        elif ln.startswith("-") and not ln.startswith("---"):
            cls = "d-del"
        elif ln.startswith("@@"):
            cls = "d-hunk"
        else:
            cls = "d-ctx"
        rendered.append(f'<span class="{cls}">{_esc(ln)}</span>')
    return '<pre class="diff-pre">' + "\n".join(rendered) + "</pre>"


def render_html(
    *,
    waiting: list[str],
    entries: list[Any],
    last_sent: str | None = None,
    include_sent: bool = False,
    cos_session: str | None = None,
    forks: list[ForkHealth] | None = None,
    repos_map: dict[str, str] | None = None,
    redact_patterns: list[str] | None = None,
    no_undo_text: str = "NO UNDO LINE (add one to the log before sending)",
    generated_at: str | None = None,
) -> str:
    """Render a self-contained, zero-CDN interactive HTML morning digest."""
    scrub = build_scrubber(redact_patterns)
    gen_stamp = generated_at or datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")
    fork_list = forks or []

    # Prepare Needs You rows
    needs_rows: list[dict[str, Any]] = []
    for raw in waiting:
        clean_raw = scrub(raw)
        urgent = "🔴" in raw[:6] or "urgent" in raw.lower()
        stripped = re.sub(r"^[🔴🟡🟢]\s*", "", clean_raw).strip()
        proj = _infer_project(stripped, "", repos_map)
        needs_rows.append({"urgent": urgent, "project": proj, "text": stripped})

    # Prepare Decision cards
    decision_rows: list[dict[str, Any]] = []
    for e in entries:
        what = scrub(getattr(e, "what", "") or getattr(e, "summary", ""))
        why = scrub(getattr(e, "why", "") or "(none)")
        undo = scrub(getattr(e, "undo", "") or no_undo_text)
        raw_actor = getattr(e, "actor", "") or getattr(e, "by", "") or ""
        by = scrub(raw_actor)
        raw_refs = getattr(e, "refs", None)
        if isinstance(raw_refs, list) and raw_refs:
            refs = [scrub(str(r)) for r in raw_refs if str(r).strip()]
        else:
            single_ref = scrub(getattr(e, "ref", "") or "")
            refs = [single_ref] if single_ref else []
        ref = refs[0] if refs else ""
        diff = scrub(getattr(e, "diff", "") or "")
        time_str = scrub(getattr(e, "time", "") or getattr(e, "ts", "") or "")
        raw_kind = (getattr(e, "kind", "") or "ops").strip().lower()
        kind = scrub(raw_kind)
        raw_scope = (getattr(e, "scope", "") or "").strip()
        scope = scrub(raw_scope) if raw_scope else "global"
        if scope and scope != "global":
            proj = scope
        else:
            inferred = _infer_project(what, " ".join(refs), repos_map)
            proj = inferred if inferred != "General" else "global"
        decision_rows.append(
            {
                "time": time_str,
                "what": what,
                "why": why,
                "undo": undo,
                "missing_undo": not bool(getattr(e, "undo", "")),
                "by": by,
                "ref": ref,
                "refs": refs,
                "diff": diff,
                "kind": kind,
                "scope": scope,
                "project": proj,
            }
        )

    # Collect unique projects for tabs
    project_counts: dict[str, int] = {}
    for row in needs_rows:
        project_counts[row["project"]] = project_counts.get(row["project"], 0) + 1
    for row in decision_rows:
        project_counts[row["project"]] = project_counts.get(row["project"], 0) + 1
    projects = sorted(project_counts.keys(), key=lambda p: (-project_counts[p], p.lower()))

    # Charts
    dec_by_proj: dict[str, int] = {}
    for row in decision_rows:
        dec_by_proj[row["project"]] = dec_by_proj.get(row["project"], 0) + 1
    dec_chart_items = [
        (p, float(c), str(c), "var(--accent)")
        for p, c in sorted(dec_by_proj.items(), key=lambda kv: (-kv[1], kv[0].lower()))[:8]
    ]
    decisions_svg = _svg_horizontal_bars(
        dec_chart_items,
        aria_label="Decisions taken by project",
        empty_text="No decisions logged in this window.",
    )

    fork_svg = ""
    if fork_list:
        color_by_st = {
            "healthy": "var(--good)",
            "warning": "var(--warn)",
            "unhealthy": "var(--bad)",
        }
        fork_chart_items = [
            (
                scrub(f.repo.rsplit("/", 1)[-1]),
                float(f.lag_days if f.lag_days is not None else (f.target_lag_days * 2.5)),
                f"{f.lag_days:g}d / {f.target_lag_days:g}d" if f.lag_days is not None else "err",
                color_by_st.get(f.status, "var(--accent)"),
            )
            for f in fork_list
        ]
        fork_svg = _svg_horizontal_bars(
            fork_chart_items,
            aria_label="Fork lag days versus target",
            empty_text="No forks configured.",
        )

    # KPI cards
    urgent_count = sum(1 for r in needs_rows if r["urgent"])
    healthy_forks = sum(1 for f in fork_list if f.status == "healthy")
    unhealthy_forks = sum(1 for f in fork_list if f.status == "unhealthy")
    warn_forks = sum(1 for f in fork_list if f.status == "warning")

    kpis = [
        (
            str(len(needs_rows)),
            "Needs you",
            f"{urgent_count} urgent"
            if urgent_count
            else ("items waiting" if needs_rows else "all clear"),
            "kpi-hot" if urgent_count else ("kpi-warn" if needs_rows else "kpi-good"),
        ),
        (
            str(len(decision_rows)),
            "Decisions taken",
            f"since {scrub(last_sent)}" if (last_sent and not include_sent) else "in this digest",
            "",
        ),
        (
            str(len(projects)),
            "Projects",
            "covered in digest" if projects else "none",
            "",
        ),
    ]
    if fork_list:
        fk_cls = "kpi-hot" if unhealthy_forks else ("kpi-warn" if warn_forks else "kpi-good")
        fk_sub = (
            f"{unhealthy_forks} unhealthy · {warn_forks} warning"
            if (unhealthy_forks or warn_forks)
            else "all within target"
        )
        kpis.append((f"{healthy_forks}/{len(fork_list)}", "Forks healthy", fk_sub, fk_cls))

    kpi_html = "".join(
        f'<div class="kpi {cls}"><b>{_esc(val)}</b><span class="kpi-lbl">{_esc(lbl)}</span>'
        f'<span class="kpi-sub">{_esc(sub)}</span></div>'
        for val, lbl, sub, cls in kpis
    )

    # Project filter tabs
    tabs_html = '<button type="button" class="tab on" data-project="all">All</button>' + "".join(
        f'<button type="button" class="tab" data-project="{_esc(p)}">'
        f'{_esc(p)} <span class="tab-n">{project_counts[p]}</span></button>'
        for p in projects
    )

    # Needs You table
    if needs_rows:
        tr_html = "".join(
            f'<tr class="filterable" data-project="{_esc(r["project"])}" '
            f'data-search="{_esc((r["project"] + " " + r["text"]).lower())}">'
            f'<td><span class="pill {"p-bad" if r["urgent"] else "p-warn"}">'
            f"{'Urgent' if r['urgent'] else 'Decide'}</span></td>"
            f'<td><span class="chip">{_esc(r["project"])}</span></td>'
            f'<td class="wrap">{_linkify(r["text"])}</td>'
            f"</tr>"
            for r in needs_rows
        )
        needs_body = (
            '<div class="table-wrap"><table class="data-tbl">'
            "<thead><tr><th>Priority</th><th>Project</th><th>Item</th></tr></thead>"
            f"<tbody>{tr_html}</tbody></table></div>"
        )
    else:
        needs_body = '<div class="clear-box">✓ All clear — nothing waits for you.</div>'

    # Fork vs Upstream Health section
    forks_section_html = ""
    if fork_list:
        fork_rows_html: list[str] = []
        for fk in fork_list:
            pill_cls = {
                "healthy": "p-good",
                "warning": "p-warn",
                "unhealthy": "p-bad",
            }.get(fk.status, "p-warn")
            behind_txt = "–" if fk.commits_behind is None else f"{fk.commits_behind} behind"
            ahead_txt = "–" if fk.commits_ahead is None else f"{fk.commits_ahead} ahead"
            lag_txt = "–" if fk.lag_days is None else f"{fk.lag_days:g}d / {fk.target_lag_days:g}d"
            mb_txt = scrub(fk.merge_base_date[:10]) if fk.merge_base_date else "–"
            links: list[str] = []
            if safe_cmp := _safe_href(scrub(fk.compare_url)):
                links.append(
                    f'<a class="btn" href="{_esc(safe_cmp)}" target="_blank" rel="noopener noreferrer">Compare ↗</a>'
                )
            if safe_pr := _safe_href(scrub(fk.pr_url)):
                links.append(
                    f'<a class="btn" href="{_esc(safe_pr)}" target="_blank" rel="noopener noreferrer">Sync PR ↗</a>'
                )
            if (
                fk.sync_url
                and fk.sync_url != fk.pr_url
                and (safe_sync := _safe_href(scrub(fk.sync_url)))
            ):
                links.append(
                    f'<a class="btn" href="{_esc(safe_sync)}" target="_blank" rel="noopener noreferrer">Run ↗</a>'
                )
            fork_rows_html.append(
                f'<tr class="fork-row st-{_esc(fk.status)}">'
                f'<td><span class="pill {pill_cls}">{_esc(fk.label)}</span></td>'
                f"<td><strong>{_esc(scrub(fk.repo))}</strong><code>:{_esc(scrub(fk.branch))}</code>"
                f'<div class="muted small">vs {_esc(scrub(fk.upstream))}:{_esc(scrub(fk.upstream_branch))}</div></td>'
                f'<td class="num">{_esc(behind_txt)}<div class="muted small">{_esc(ahead_txt)}</div></td>'
                f'<td class="num">{_esc(lag_txt)}<div class="muted small">base {_esc(mb_txt)}</div></td>'
                f'<td class="wrap">{_esc(scrub(fk.reason))}</td>'
                f'<td class="actions">{"".join(links)}</td>'
                f"</tr>"
            )
        forks_section_html = (
            '<section class="zone" id="forks-section">'
            '<div class="zone-head"><div class="zone-title">Fork vs. Upstream Health</div>'
            f'<span class="muted small">{healthy_forks}/{len(fork_list)} healthy</span></div>'
            '<div class="zone-body">'
            '<div class="table-wrap"><table class="data-tbl">'
            "<thead><tr><th>Status</th><th>Fork</th><th>Commits</th><th>Lag / Target</th>"
            "<th>Reason</th><th>Links</th></tr></thead>"
            f"<tbody>{''.join(fork_rows_html)}</tbody></table></div>"
            "</div></section>"
        )

    # Visual charts section
    charts_grid = (
        '<div class="charts-grid">'
        f'<div class="chart-card"><div class="sub">Decisions by project</div>{decisions_svg}</div>'
        + (
            f'<div class="chart-card"><div class="sub">Fork lag vs. target (days)</div>{fork_svg}</div>'
            if fork_svg
            else ""
        )
        + "</div>"
    )

    # Collapsible Decision cards grouped by kind -> scope
    if decision_rows:
        by_kind: dict[str, dict[str, list[dict[str, Any]]]] = {}
        for row in decision_rows:
            by_kind.setdefault(row["kind"], {}).setdefault(row["scope"], []).append(row)
        ordered_kinds = [k for k in KIND_ORDER if k in by_kind] + sorted(
            k for k in by_kind if k not in KIND_ORDER
        )

        groups_html: list[str] = []
        card_idx = 0
        for kind in ordered_kinds:
            kind_label = KIND_LABELS.get(kind, kind.replace("_", " ").title())
            kind_pill_cls = KIND_PILL_CLASSES.get(kind, "p-info")
            scopes_map = by_kind[kind]
            ordered_scopes = (["global"] if "global" in scopes_map else []) + sorted(
                (s for s in scopes_map if s != "global"), key=str.lower
            )
            kind_total = sum(len(scopes_map[s]) for s in ordered_scopes)
            scope_blocks: list[str] = []
            for scope in ordered_scopes:
                cards_html: list[str] = []
                for d in scopes_map[scope]:
                    ref_html = ""
                    if d["refs"]:
                        rendered_refs: list[str] = []
                        for r_item in d["refs"]:
                            if safe_ref := _safe_href(r_item):
                                rendered_refs.append(
                                    f'<a href="{_esc(safe_ref)}" target="_blank" rel="noopener noreferrer">'
                                    f"{_esc(r_item)}</a>"
                                )
                            else:
                                rendered_refs.append(_linkify(r_item))
                        ref_lbl = "Ref:" if len(rendered_refs) == 1 else "Refs:"
                        ref_html = (
                            f'<div><span class="k">{ref_lbl}</span> '
                            f"{', '.join(rendered_refs)}</div>"
                        )
                    diff_html = (
                        f'<details class="diff-fold"><summary>Unified diff</summary>{_render_diff_html(d["diff"])}</details>'
                        if d["diff"]
                        else ""
                    )
                    undo_cls = "st-bad" if d["missing_undo"] else ""
                    warn_badge = (
                        ' <span class="pill p-bad">NO UNDO</span>' if d["missing_undo"] else ""
                    )
                    by_chip = f'<span class="chip">by {_esc(d["by"])}</span>' if d["by"] else ""
                    refs_blob = " ".join(d["refs"])
                    search_blob = (
                        f"{d['kind']} {d['scope']} {d['project']} {d['what']} {d['why']} "
                        f"{d['undo']} {d['by']} {refs_blob}"
                    ).lower()
                    open_attr = " open" if card_idx < 3 else ""
                    card_idx += 1
                    cards_html.append(
                        f'<details class="decision-card filterable"{open_attr} '
                        f'data-project="{_esc(d["project"])}" data-kind="{_esc(d["kind"])}" '
                        f'data-scope="{_esc(d["scope"])}" data-search="{_esc(search_blob)}">'
                        f"<summary>"
                        f'<span class="dc-title">{_esc(d["what"])}{warn_badge}</span>'
                        f'<span class="dc-meta">'
                        f'<span class="pill {kind_pill_cls}">{_esc(kind_label)}</span>'
                        f'<span class="chip">{_esc(d["scope"])}</span>'
                        f'{by_chip}<span class="muted small">{_esc(d["time"])}</span></span>'
                        f"</summary>"
                        f'<div class="dc-body">'
                        f'<div><span class="k">Why:</span> {_linkify(d["why"])}</div>'
                        f'<div class="{undo_cls}"><span class="k">Undo:</span> {_linkify(d["undo"])}</div>'
                        f"{ref_html}{diff_html}"
                        f"</div></details>"
                    )
                scope_blocks.append(
                    f'<div class="scope-group" data-scope="{_esc(scope)}">'
                    f'<h4 class="group-scope">{_esc(scope)} '
                    f'<span class="muted small">({len(scopes_map[scope])})</span></h4>'
                    f"{''.join(cards_html)}</div>"
                )
            groups_html.append(
                f'<div class="kind-group" data-kind="{_esc(kind)}">'
                f'<h3 class="group-kind">'
                f'<span class="pill {kind_pill_cls}">{_esc(kind_label)}</span> '
                f'<span class="muted small">({kind_total})</span></h3>'
                f"{''.join(scope_blocks)}</div>"
            )
        decisions_body = "".join(groups_html)
    else:
        decisions_body = '<div class="muted small">No decision was taken for you.</div>'

    reply_note = (
        f"Reply in session {scrub(cos_session)}."
        if cos_session
        else "Reply to the chief of staff's own session."
    )
    since_note = (
        f"Since the digest sent {scrub(last_sent)}." if (last_sent and not include_sent) else ""
    )

    page = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Morning Digest</title>
<style>
:root{{color-scheme:light;--bg:#f5f6f8;--card:#ffffff;--card2:#fafbfc;--line:#e4e6eb;--t1:#17191c;--t2:#5f6672;--accent:#1a62bd;
--good:#117a37;--good-bg:#e7f6ec;--warn:#9a5b00;--warn-bg:#fff4d6;--bad:#c02626;--bad-bg:#fdecec;--bar-bg:#e7ebf0;--code-bg:#f0f2f5}}
@media (prefers-color-scheme:dark){{:root:not([data-theme="light"]){{color-scheme:dark;--bg:#101215;--card:#181b20;--card2:#1f2329;--line:#2b3038;--t1:#f0f2f5;--t2:#9aa2ae;--accent:#6daeff;
--good:#48d66c;--good-bg:#122e1a;--warn:#f5be4f;--warn-bg:#33270d;--bad:#ff7b7b;--bad-bg:#3b1616;--bar-bg:#2a303a;--code-bg:#22262e}}}}
:root[data-theme="dark"]{{color-scheme:dark;--bg:#101215;--card:#181b20;--card2:#1f2329;--line:#2b3038;--t1:#f0f2f5;--t2:#9aa2ae;--accent:#6daeff;
--good:#48d66c;--good-bg:#122e1a;--warn:#f5be4f;--warn-bg:#33270d;--bad:#ff7b7b;--bad-bg:#3b1616;--bar-bg:#2a303a;--code-bg:#22262e}}
*{{box-sizing:border-box}}
body{{margin:0;background:var(--bg);color:var(--t1);font:14.5px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif}}
main{{max-width:1120px;margin:0 auto;padding:18px 16px 48px}}
a{{color:var(--accent);text-decoration:none}}a:hover{{text-decoration:underline}}
header{{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:10px 16px;margin-bottom:14px}}
.head-l{{display:flex;flex-wrap:wrap;align-items:baseline;gap:8px 12px}}
.head-r{{display:flex;flex-wrap:wrap;align-items:center;gap:8px}}
h1{{font-size:22px;font-weight:700;margin:0;letter-spacing:-.01em}}
.muted{{color:var(--t2)}}.small{{font-size:12.5px}}.st-bad{{color:var(--bad)}}
.pill-link,button.pill-btn{{display:inline-flex;align-items:center;gap:6px;font:inherit;font-size:12.5px;padding:5px 11px;border-radius:999px;background:var(--card);border:1px solid var(--line);color:var(--t1);cursor:pointer}}
.pill-link:hover,button.pill-btn:hover{{border-color:var(--accent);text-decoration:none}}
.banner{{font-size:13px;color:var(--t2);background:var(--card);border:1px solid var(--line);border-radius:10px;padding:9px 13px;margin-bottom:14px;display:flex;flex-wrap:wrap;justify-content:space-between;gap:6px 14px}}
.kpis{{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:10px;margin-bottom:14px}}
.kpi{{display:flex;flex-direction:column;background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 14px}}
.kpi b{{font-size:26px;line-height:1.15;font-variant-numeric:tabular-nums}}
.kpi-lbl{{font-size:13px;font-weight:600;margin-top:4px}}.kpi-sub{{font-size:12px;color:var(--t2);margin-top:2px}}
.kpi-hot{{border-color:var(--bad);background:var(--bad-bg)}}.kpi-hot b{{color:var(--bad)}}
.kpi-warn{{border-color:var(--warn)}}.kpi-warn b{{color:var(--warn)}}
.kpi-good{{border-color:var(--good)}}.kpi-good b{{color:var(--good)}}
.toolbar{{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:10px;margin-bottom:14px}}
.tabs{{display:flex;flex-wrap:wrap;gap:6px}}
.tab{{cursor:pointer;font:inherit;font-size:12.5px;font-weight:600;padding:5px 11px;border-radius:999px;border:1px solid var(--line);background:var(--card);color:var(--t2)}}
.tab.on{{background:var(--t1);border-color:var(--t1);color:var(--card)}}
.tab-n{{opacity:.75;font-weight:500;margin-left:3px}}
.search-box{{display:flex;align-items:center;gap:8px;flex:1;justify-content:flex-end;min-width:210px}}
.search-box input{{width:100%;max-width:280px;padding:6px 11px;border-radius:8px;border:1px solid var(--line);background:var(--card);color:var(--t1);font:inherit;font-size:13px}}
.zone{{background:var(--card);border:1px solid var(--line);border-radius:12px;margin-bottom:14px;overflow:hidden}}
.zone-head{{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:8px;padding:11px 14px;border-bottom:1px solid var(--line);background:var(--card2)}}
.zone-title{{font-weight:700;font-size:15.5px}}
.zone-body{{padding:12px 14px}}
.clear-box{{padding:10px 12px;border-radius:8px;background:var(--good-bg);color:var(--good);font-weight:600;font-size:13.5px}}
.table-wrap{{overflow-x:auto}}
.data-tbl{{border-collapse:collapse;width:100%;font-size:13.5px}}
.data-tbl th,.data-tbl td{{text-align:left;padding:8px 10px 8px 0;border-top:1px solid var(--line);vertical-align:top}}
.data-tbl thead th{{border-top:0;font-size:11.5px;text-transform:uppercase;letter-spacing:.04em;color:var(--t2)}}
.data-tbl td.num{{white-space:nowrap;font-variant-numeric:tabular-nums}}
.data-tbl td.wrap{{overflow-wrap:anywhere}}
.data-tbl td.actions{{white-space:nowrap;display:flex;gap:6px;flex-wrap:wrap}}
.pill{{display:inline-block;font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:.03em;padding:2px 8px;border-radius:999px;white-space:nowrap}}
.p-good{{background:var(--good-bg);color:var(--good)}}.p-warn{{background:var(--warn-bg);color:var(--warn)}}.p-bad{{background:var(--bad-bg);color:var(--bad)}}.p-info{{background:var(--code-bg);color:var(--accent)}}
.kind-group{{margin-bottom:16px}}.kind-group:last-child{{margin-bottom:0}}
.group-kind{{display:flex;align-items:center;gap:8px;margin:0 0 8px;font-size:13.5px;font-weight:700}}
.scope-group{{margin:0 0 10px 4px;padding-left:10px;border-left:2px solid var(--line)}}
.group-scope{{margin:0 0 6px;font-size:12.5px;font-weight:650;color:var(--t2)}}
.chip{{display:inline-flex;align-items:center;font-size:11.5px;padding:1px 7px;border-radius:6px;background:var(--code-bg);color:var(--t2);white-space:nowrap}}
.btn{{display:inline-flex;align-items:center;font-size:12px;font-weight:600;padding:3px 9px;border-radius:7px;border:1px solid var(--line);background:var(--card2);color:var(--accent);white-space:nowrap}}
.btn:hover{{border-color:var(--accent);text-decoration:none}}
.charts-grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:12px;margin-bottom:14px}}
.chart-card{{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:12px 14px}}
.sub{{font-size:11.5px;font-weight:700;color:var(--t2);text-transform:uppercase;letter-spacing:.05em;margin-bottom:8px}}
.chart-svg{{width:100%;height:auto;display:block}}
.svg-lbl{{fill:var(--t2);font-size:11.5px}}.svg-val{{fill:var(--t1);font-size:11.5px;font-weight:600}}.svg-track{{fill:var(--bar-bg)}}
.decision-card{{border:1px solid var(--line);border-radius:10px;margin:8px 0;background:var(--card);overflow:hidden}}
.decision-card>summary{{cursor:pointer;list-style:none;padding:10px 12px;display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:6px 10px;background:var(--card2)}}
.decision-card>summary::-webkit-details-marker{{display:none}}
.dc-title{{font-weight:650;font-size:14px;overflow-wrap:anywhere}}
.dc-meta{{display:flex;flex-wrap:wrap;align-items:center;gap:6px}}
.dc-body{{padding:10px 14px 12px;border-top:1px solid var(--line);display:flex;flex-direction:column;gap:6px;font-size:13.5px;overflow-wrap:anywhere}}
.k{{font-weight:650;color:var(--t2)}}
.diff-fold{{margin-top:6px}}.diff-fold>summary{{cursor:pointer;font-size:12.5px;font-weight:600;color:var(--accent)}}
.diff-pre{{margin:6px 0 0;padding:10px;border-radius:8px;background:var(--code-bg);overflow-x:auto;font:12px/1.45 ui-monospace,SFMono-Regular,Menlo,monospace}}
.d-add{{color:var(--good)}}.d-del{{color:var(--bad)}}.d-hunk{{color:var(--accent)}}
.hidden{{display:none !important}}
footer{{margin-top:18px;font-size:12.5px;color:var(--t2);text-align:center}}
@media (max-width:640px){{main{{padding:12px 10px 36px}}.search-box{{justify-content:stretch}}.search-box input{{max-width:none}}}}
</style>
</head>
<body>
<main>
  <header>
    <div class="head-l">
      <h1>Morning Digest</h1>
      <span class="pill p-warn">DRAFT</span>
      <span class="muted small">{_esc(gen_stamp)}</span>
    </div>
    <div class="head-r">
      <a class="pill-link" href="/">← Factory</a>
      <button type="button" class="pill-btn" id="theme-toggle" aria-label="Toggle dark or light theme">Theme</button>
    </div>
  </header>

  <div class="banner">
    <span>{_esc(reply_note)}</span>
    <span>{_esc(since_note)}</span>
  </div>

  <section class="kpis" aria-label="Key metrics">
    {kpi_html}
  </section>

  <div class="toolbar">
    <div class="tabs" id="project-tabs" role="tablist" aria-label="Filter by project">
      {tabs_html}
    </div>
    <div class="search-box">
      <input type="search" id="digest-search" placeholder="Search needs &amp; decisions…" aria-label="Search digest">
      <button type="button" class="pill-btn" id="toggle-all">Expand all</button>
    </div>
  </div>

  <section class="zone" id="needs-section">
    <div class="zone-head">
      <div class="zone-title">Needs You</div>
      <span class="muted small">{len(needs_rows)} item{"s" if len(needs_rows) != 1 else ""}</span>
    </div>
    <div class="zone-body">{needs_body}</div>
  </section>

  {forks_section_html}

  {charts_grid}

  <section class="zone" id="decisions-section">
    <div class="zone-head">
      <div class="zone-title">Decisions Taken</div>
      <span class="muted small">{len(decision_rows)} decision{"s" if len(decision_rows) != 1 else ""}</span>
    </div>
    <div class="zone-body">{decisions_body}</div>
  </section>

  <footer>Not sent. Send it by hand, then run <code>decisions.py sent --via &lt;where&gt;</code>; a scheduled send is never used.</footer>
</main>
<script>
(function(){{
  const root = document.documentElement;
  const saved = localStorage.getItem("digest_theme");
  if (saved === "dark" || saved === "light") root.setAttribute("data-theme", saved);
  const tbtn = document.getElementById("theme-toggle");
  function syncThemeLabel(){{
    const cur = root.getAttribute("data-theme");
    const isDark = cur === "dark" || (!cur && window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches);
    tbtn.textContent = isDark ? "☀ Light" : "☾ Dark";
  }}
  syncThemeLabel();
  tbtn.addEventListener("click", function(){{
    const cur = root.getAttribute("data-theme");
    const isDark = cur === "dark" || (!cur && window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches);
    const next = isDark ? "light" : "dark";
    root.setAttribute("data-theme", next);
    localStorage.setItem("digest_theme", next);
    syncThemeLabel();
  }});

  let activeProj = "all";
  const searchEl = document.getElementById("digest-search");
  const items = Array.from(document.querySelectorAll(".filterable"));
  function applyFilters(){{
    const q = (searchEl.value || "").trim().toLowerCase();
    items.forEach(function(el){{
      const p = el.getAttribute("data-project") || "";
      const txt = el.getAttribute("data-search") || "";
      const show = (activeProj === "all" || p === activeProj) && (!q || txt.includes(q));
      el.classList.toggle("hidden", !show);
    }});
    document.querySelectorAll(".scope-group").forEach(function(sg){{
      const anyVisible = sg.querySelector(".decision-card:not(.hidden)") !== null;
      sg.classList.toggle("hidden", !anyVisible);
    }});
    document.querySelectorAll(".kind-group").forEach(function(kg){{
      const anyVisible = kg.querySelector(".scope-group:not(.hidden)") !== null;
      kg.classList.toggle("hidden", !anyVisible);
    }});
  }}
  document.getElementById("project-tabs").addEventListener("click", function(ev){{
    const btn = ev.target.closest("button.tab");
    if (!btn) return;
    activeProj = btn.getAttribute("data-project") || "all";
    document.querySelectorAll("#project-tabs button.tab").forEach(function(b){{
      b.classList.toggle("on", b === btn);
    }});
    applyFilters();
  }});
  searchEl.addEventListener("input", applyFilters);

  const toggleAllBtn = document.getElementById("toggle-all");
  let expanded = false;
  toggleAllBtn.addEventListener("click", function(){{
    expanded = !expanded;
    document.querySelectorAll("details.decision-card").forEach(function(d){{ d.open = expanded; }});
    toggleAllBtn.textContent = expanded ? "Collapse all" : "Expand all";
  }});
}})();
</script>
</body>
</html>
"""
    return scrub(page)
