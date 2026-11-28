"""定向赛完赛核定求解器。

模型：
  起点时刻 S（固定），依次过站 s_1..s_N（N <= 12，同站可重复），终点时刻 E（固定）。
  段 i（0..N）有最短耗时 d_i：t_{i+1} - t_i >= d_i，其中 t_0 = S，t_{N+1} = E。
  每次过站用本站的一条凭据：
    - 电子打卡：过站时刻固定为打卡时刻；
    - 纸签：过站时刻可任选，但必须同时落在纸签区间与本站故障时段内（取交集）。
  同一凭据只能用一次（纸签用位掩码跟踪；电子打卡时刻唯一，
  而各段最短耗时为正数保证过站时刻严格递增，故打卡天然不可能被两次使用）。
目标：用纸签最少；同等纸签数下给出最早可行时刻。
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class CredentialOption:
    """某次过站可用的一条凭据（已折算成可用时刻闭区间 [lo, hi]）。"""

    kind: str  # "punch" | "slip"
    credential_id: int
    station: int
    lo: int
    hi: int
    slip_index: int | None = None  # 纸签的全局序号（位掩码用），打卡为 None


@dataclass
class VisitPlan:
    visit: int  # 第几次过站（1 起）
    station: int
    kind: str  # "punch" | "slip"
    credential_id: int
    time: int  # 可行过站时刻（最早）


@dataclass
class SolveResult:
    solvable: bool
    min_papers: int | None = None
    visits: list[VisitPlan] = field(default_factory=list)
    message: str = ""


def build_options(
    station: int,
    punches: list[tuple[int, int]],
    slips: list[tuple[int, int, int, int]],
    failure_window: tuple[int, int] | None,
) -> list[CredentialOption]:
    """汇总某站一次过站的可用凭据。

    punches: [(id, time)]；slips: [(全局序号, id, start, end)]；
    failure_window: 本站故障时段 (start, end)，未设则纸签不可用。
    """
    options: list[CredentialOption] = []
    for pid, t in punches:
        options.append(CredentialOption("punch", pid, station, t, t, None))
    if failure_window is not None:
        fa, fb = failure_window
        for gidx, sid, a, b in slips:
            lo, hi = max(a, fa), min(b, fb)
            if lo <= hi:
                options.append(CredentialOption("slip", sid, station, lo, hi, gidx))
    return options


def solve_course(
    start: int,
    end: int,
    segments: list[int],
    stations: list[int],
    options_per_visit: list[list[CredentialOption]],
) -> SolveResult:
    """求用纸签最少的完赛方案；无解返回 solvable=False（凭据不足）。"""
    n = len(stations)
    # dp[i][mask] = 第 i 次过站的最早可行时刻；mask 为已用纸签的位掩码。
    # 第 0 次“过站”即起点：时刻固定、未用纸签。
    dp: list[dict[int, int]] = [{0: start}]
    parents: list[dict[int, tuple[int, CredentialOption, int]]] = []

    for i in range(1, n + 1):
        d_prev = segments[i - 1]
        cur: dict[int, int] = {}
        par: dict[int, tuple[int, CredentialOption, int]] = {}
        for mask, t_prev in dp[i - 1].items():
            base = t_prev + d_prev
            for c in options_per_visit[i - 1]:
                if c.slip_index is None:
                    nm = mask
                else:
                    bit = 1 << c.slip_index
                    if mask & bit:
                        continue  # 同一纸签只能用一次
                    nm = mask | bit
                t = base if base > c.lo else c.lo
                if t > c.hi:
                    continue
                if nm not in cur or t < cur[nm]:
                    cur[nm] = t
                    par[nm] = (mask, c, t)
        if not cur:
            return SolveResult(False, message="凭据不足")
        cur, par = _prune(cur, par)
        dp.append(cur)
        parents.append(par)

    d_last = segments[n]
    best_mask: int | None = None
    best_papers: int | None = None
    for mask, t in dp[n].items():
        if t + d_last <= end:
            papers = mask.bit_count()
            if (
                best_papers is None
                or papers < best_papers
                or (papers == best_papers and t < dp[n][best_mask])
            ):
                best_mask, best_papers = mask, papers
    if best_mask is None:
        return SolveResult(False, message="凭据不足")

    visits: list[VisitPlan] = []
    mask = best_mask
    for i in range(n, 0, -1):
        prev_mask, c, t = parents[i - 1][mask]
        visits.append(VisitPlan(i, stations[i - 1], c.kind, c.credential_id, t))
        mask = prev_mask
    visits.reverse()
    return SolveResult(True, best_papers, visits)


def _prune(
    cur: dict[int, int],
    par: dict[int, tuple[int, CredentialOption, int]],
    threshold: int = 512,
) -> tuple[dict[int, int], dict[int, tuple[int, CredentialOption, int]]]:
    """支配剪枝：纸签更少（mask 为其子集）且时刻不晚的状态支配另一状态。"""
    if len(cur) <= threshold:
        return cur, par
    items = sorted(cur.items(), key=lambda kv: (kv[0].bit_count(), kv[1]))
    kept: list[tuple[int, int]] = []
    new_cur: dict[int, int] = {}
    for m, t in items:
        if any(kt <= t and (km & m) == km for km, kt in kept):
            continue
        kept.append((m, t))
        new_cur[m] = t
    return new_cur, {m: par[m] for m in new_cur}


@dataclass
class VerifyOutcome:
    ok: bool
    times: list[int] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def verify_assignment(
    start: int,
    end: int,
    segments: list[int],
    stations: list[int],
    windows: list[tuple[int, int]],
) -> VerifyOutcome:
    """按站序给定凭据（已折算为可用区间）时，校验各段最短耗时并给出逐站时刻。

    时刻取最早可行值；任一区间放不下即判定不可行。
    """
    n = len(stations)
    t = start
    times: list[int] = []
    for i in range(n):
        lo, hi = windows[i]
        t = max(lo, t + segments[i])
        if t > hi:
            return VerifyOutcome(
                False,
                errors=[
                    f"第{i + 1}次过站（站{stations[i]}）：按最短耗时最早 {t} 秒，"
                    f"已超出凭据可用上限 {hi} 秒"
                ],
            )
        times.append(t)
    if t + segments[n] > end:
        return VerifyOutcome(
            False,
            errors=[
                f"末段：最后一次过站 {t} 秒 + 最短耗时 {segments[n]} 秒，"
                f"超出终点时刻 {end} 秒"
            ],
        )
    return VerifyOutcome(True, times=times)
