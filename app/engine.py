"""Pure domain logic for the two-executor alarm dispatch drill.

Two query executors (machines) exist: ``M1`` and ``M2``.  Every order enters
its own alarms and ledger rows on each machine.

Ledger placement (装载位置)
---------------------------
Every entered ledger row must be loaded into at least one machine's single
per-order batch.  A row whose *source* (the machine it was entered on) differs
from the machine that loads it is read cross-machine while loading
(跨机装载), billed once per row; the loaded copy can then be reused by every
alarm of the same device on that machine.

While associating an alarm on a processor that does not have the needed row in
its batch, the processor performs a real remote query against the ledger
source machine (远查原机台账), billed per row.  An alarm processed away from
its source machine has to be re-dispatched and really read from its source
(改派告警), also billed per row.

:func:`evaluate_plan` enumerates every legal placement (with two machines a
row can be loaded on M1 only, M2 only or both) and picks the arrangement with
the minimum number of cross-machine reads that fits both machines' remaining
ledger capacity and the order quota.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

MACHINES = ("M1", "M2")
MAX_DEVICES = 12

# A line is "key,value"; accept ASCII / full-width commas and surrounding spaces.
_SPLIT_RE = re.compile(r"[,，]")


@dataclass
class Alarm:
    alarm_id: str
    device_id: str


@dataclass
class LedgerRow:
    device_id: str
    team: str


@dataclass
class Assignment:
    """One alarm dispatch / association descriptor."""

    alarm_id: str
    device_id: str
    machine: str            # the machine that processes this alarm
    team: Optional[str]     # None / blank when the device has no ledger row
    ledger_cross: bool      # association performs a remote ledger query
    alarm_cross: bool       # True if the alarm had to be read from its source
    # --- extended fields (new placement-aware model) ---
    source: Optional[str] = None          # alarm source / entry machine
    ledger_source: Optional[str] = None   # ledger row source machine
    ledger_loaded: bool = False           # row already in this machine's batch
    ledger_query: bool = False            # == ledger_cross (remote query)

    def dispatch_ref(self) -> Dict[str, str]:
        """The only fields a dispatch carries: alarm no, device no, source."""
        return {
            "alarm_id": self.alarm_id,
            "device_id": self.device_id,
            "source": self.source or MACHINES[0],
        }


@dataclass
class Plan:
    feasible: bool
    reason: str = ""
    assignments: List[Assignment] = field(default_factory=list)
    # minimum cross-machine rows actually needed (load + alarm + ledger query)
    cross_rows: int = 0
    # ledger rows each machine loads once for this order (= placement counts)
    loads: Dict[str, int] = field(default_factory=dict)
    detail: Dict[str, int] = field(default_factory=dict)
    # machine -> device ids placed in that machine's single batch
    placements: Dict[str, List[str]] = field(default_factory=dict)
    # cross-machine load reads performed by each loading machine
    load_cross_by_machine: Dict[str, int] = field(default_factory=dict)

    # Convenience aliases for callers/tests using the Chinese-domain wording.
    @property
    def load_positions(self) -> Dict[str, List[str]]:
        return self.placements

    @property
    def loading_positions(self) -> Dict[str, List[str]]:
        return self.placements

    @property
    def placement(self) -> Dict[str, List[str]]:
        return self.placements

    @property
    def load_plan(self) -> Dict[str, List[str]]:
        return self.placements


def split_key_value(line: str) -> Tuple[str, str]:
    """Split one textarea line into a (key, value) pair."""
    parts = _SPLIT_RE.split(line.strip(), maxsplit=1)
    key = parts[0].strip()
    value = parts[1].strip() if len(parts) > 1 else ""
    return key, value


def parse_pairs(text: str) -> List[Tuple[str, str]]:
    """Parse multi-line ``key,value`` input, skipping blank lines."""
    out: List[Tuple[str, str]] = []
    for raw in (text or "").splitlines():
        if not raw.strip():
            continue
        out.append(split_key_value(raw))
    return out


def parse_alarms(text: str) -> Tuple[List[Alarm], List[str]]:
    """Parse alarm textarea content. Returns (alarms, errors)."""
    errors: List[str] = []
    alarms: List[Alarm] = []
    seen_ids: set = set()
    for line_no, pair in enumerate(parse_pairs(text), start=1):
        alarm_id, device_id = pair
        if not alarm_id or not device_id:
            errors.append(f"第 {line_no} 行告警格式应为「告警号,设备号」")
            continue
        if alarm_id in seen_ids:
            errors.append(f"告警号重复：{alarm_id}")
            continue
        seen_ids.add(alarm_id)
        alarms.append(Alarm(alarm_id, device_id))
    return alarms, errors


def parse_ledger(text: str) -> Tuple[List[LedgerRow], List[str]]:
    """Parse ledger textarea content. Returns (ledger rows, errors)."""
    errors: List[str] = []
    rows: List[LedgerRow] = []
    seen_devices: set = set()
    for line_no, pair in enumerate(parse_pairs(text), start=1):
        device_id, team = pair
        if not device_id or not team:
            errors.append(f"第 {line_no} 行台账格式应为「设备号,班组」")
            continue
        if device_id in seen_devices:
            errors.append(f"台账设备号重复：{device_id}")
            continue
        seen_devices.add(device_id)
        rows.append(LedgerRow(device_id, team))
    return rows, errors


def _find_home(alarm: Alarm, per_machine_alarms: Dict[str, List[Alarm]]) -> str:
    for machine in MACHINES:
        if any(a.alarm_id == alarm.alarm_id for a in per_machine_alarms[machine]):
            return machine
    return MACHINES[0]


# Placement options for one ledger row with source ``lh``.
# value: (set of loading machines, footprint {m: rows}, cross_load_reads)
def _placement_options(lh: str) -> List[Tuple[str, set, Dict[str, int], int]]:
    other = MACHINES[1] if lh == MACHINES[0] else MACHINES[0]
    return [
        # code, loaded set, footprint, cross-load reads
        ("src", {lh}, {lh: 1, other: 0}, 0),
        ("other", {other}, {lh: 0, other: 1}, 1),
        ("both", {lh, other}, {lh: 1, other: 1}, 1),
    ]


def _choose_processor(
    alarm: Alarm,
    source: str,
    lh: Optional[str],
    loaded: set,
    team: Optional[str],
) -> Tuple[str, bool, bool]:
    """Pick the cheapest processor for one alarm under a fixed placement.

    Returns (machine, alarm_cross, ledger_query).
    """
    other = MACHINES[1] if source == MACHINES[0] else MACHINES[0]

    def cost(machine: str) -> int:
        total = 0
        if machine != source:
            total += 1  # re-dispatch: really read the alarm from its source
        if lh is not None and machine not in loaded and machine != lh:
            total += 1  # remote query of the origin ledger row
        return total

    candidates = sorted(
        MACHINES,
        key=lambda machine: (
            cost(machine),
            0 if machine == source else 1,
            0 if machine == MACHINES[0] else 1,
        ),
    )
    chosen = candidates[0]
    alarm_cross = chosen != source
    ledger_query = lh is not None and chosen not in loaded and chosen != lh
    return chosen, alarm_cross, ledger_query


def evaluate_plan(
    per_machine_alarms: Dict[str, List[Alarm]],
    per_machine_ledger: Dict[str, List[LedgerRow]],
    quota: int,
    capacities: Optional[Dict[str, int]] = None,
    remaining: Optional[Dict[str, int]] = None,
) -> Plan:
    """Build the minimum cross-read arrangement that fits quota and capacity.

    The signature mirrors the original drill engine: ``capacities`` is accepted
    for API symmetry while ``remaining`` (spare rows per machine after other
    active orders' reservations) drives feasibility.
    """
    if remaining is None:
        remaining = {m: (capacities or {}).get(m, 0) for m in MACHINES}
    rem = {m: max(0, int(remaining.get(m, 0))) for m in MACHINES}

    # device -> ledger source / team (global uniqueness validated by Store)
    ledger_source: Dict[str, str] = {}
    team_by_device: Dict[str, str] = {}
    ledger_rows: List[Tuple[str, str]] = []  # (device, source) in input order
    seen: set = set()
    for machine in MACHINES:
        for row in per_machine_ledger.get(machine, []):
            if row.device_id not in seen:
                seen.add(row.device_id)
                ledger_rows.append((row.device_id, machine))
            ledger_source[row.device_id] = machine
            team_by_device[row.device_id] = row.team

    # deterministic alarm order: M1 alarms then M2 alarms
    ordered_alarms: List[Tuple[Alarm, str]] = []
    for machine in MACHINES:
        for alarm in per_machine_alarms.get(machine, []):
            ordered_alarms.append((alarm, _find_home(alarm, per_machine_alarms)))

    # Precompute, per ledger row and placement option, the optimal alarm costs.
    # row_choices[i][opt_idx] = dict(foot, load_cross, alarm_cross, query_cross,
    #                                total, picks=[(alarm_idx, processor, ac, lq)])
    alarm_index = {id(a): i for i, (a, _s) in enumerate(ordered_alarms)}
    alarms_by_device: Dict[str, List[int]] = {}
    for i, (alarm, _src) in enumerate(ordered_alarms):
        alarms_by_device.setdefault(alarm.device_id, []).append(i)

    row_choices: List[List[Dict[str, Any]]] = []
    for device, lh in ledger_rows:
        options: List[Dict[str, Any]] = []
        for code, loaded, foot, load_cross in _placement_options(lh):
            ac_total = 0
            lq_total = 0
            unloaded = 0
            picks = []
            for ai in alarms_by_device.get(device, []):
                alarm, source = ordered_alarms[ai]
                processor, ac, lq = _choose_processor(
                    alarm, source, lh, loaded, team_by_device.get(device)
                )
                ac_total += int(ac)
                lq_total += int(lq)
                if processor not in loaded:
                    unloaded += 1
                picks.append((ai, processor, ac, lq, code))
            options.append({
                "code": code,
                "loaded": loaded,
                "foot": foot,
                "load_cross": load_cross,
                "alarm_cross": ac_total,
                "query_cross": lq_total,
                "unloaded": unloaded,
                "total": load_cross + ac_total + lq_total,
                "picks": picks,
            })
        row_choices.append(options)

    # Ledger rows without any alarm still consume placement capacity; the DP
    # above already covers every ledger row.  Rows for unknown devices (no
    # ledger entry) have no placement and always process at alarm source.

    # DP over ledger rows: state (used_m1, used_m2) -> best arrangement key.
    # Candidate payload: (tie_key, option_index_per_row)
    # tie_key = (total, alarm_cross, load_cross, query_cross, foot, unloaded, signature)
    dp: Dict[Tuple[int, int], Tuple[Tuple, Tuple[int, ...]]] = {
        (0, 0): ((0, 0, 0, 0, 0, 0, ""), ())  # type: ignore[arg-type]
    }
    for i, options in enumerate(row_choices):
        ndp: Dict[Tuple[int, int], Tuple[Tuple, Tuple[int, ...]]] = {}
        for (u1, u2), (key, chosen) in dp.items():
            (base_total, base_ac, base_lc, base_q,
             base_foot, base_un, _sig) = key
            for oi, opt in enumerate(options):
                n1 = u1 + opt["foot"][MACHINES[0]]
                n2 = u2 + opt["foot"][MACHINES[1]]
                if n1 > rem[MACHINES[0]] or n2 > rem[MACHINES[1]]:
                    continue
                total = base_total + opt["total"]
                ac = base_ac + opt["alarm_cross"]
                lc = base_lc + opt["load_cross"]
                q = base_q + opt["query_cross"]
                un = base_un + opt["unloaded"]
                foot = base_foot + opt["foot"][MACHINES[0]] + opt["foot"][MACHINES[1]]
                new_chosen = chosen + (oi,)
                # stable lexicographic signature over option codes
                sig = ",".join(
                    row_choices[j][new_chosen[j]]["code"]
                    for j in range(len(new_chosen))
                )
                nkey = (total, ac, lc, q, foot, un, sig)
                old = ndp.get((n1, n2))
                if old is None or nkey < old[0]:
                    ndp[(n1, n2)] = (nkey, new_chosen)
        if not ndp:
            dp = {}
            break
        dp = ndp

    if not dp:
        # No placement fits both machines' remaining capacity.
        raw_loads = {m: len(per_machine_ledger.get(m, [])) for m in MACHINES}
        need = {m: len(per_machine_ledger.get(m, [])) for m in MACHINES}
        reason = (
            "台账容量不足（两台余量安排不下）："
            + "，".join(
                f"{m} 至少需要可装载 {need[m]} 行的安排，剩余台账容量仅 {rem[m]} 行"
                for m in MACHINES
            )
            + "（剩余台账容量不足）"
        )
        return Plan(feasible=False, reason=reason, loads=raw_loads,
                    placements={m: [] for m in MACHINES})

    # Choose the global best state by tie key.
    best_state = min(dp.keys(), key=lambda k: dp[k][0])
    key, chosen = dp[best_state]
    (total_cross, alarm_cross_total, load_cross_total,
     query_cross_total, _foot_total, _unloaded_total, _sig) = key

    placements: Dict[str, List[str]] = {m: [] for m in MACHINES}
    load_cross_by_machine = {m: 0 for m in MACHINES}
    # ai -> (processor, ac, lq)
    alarm_pick: Dict[int, Tuple[str, bool, bool]] = {}
    for ri, (device, lh) in enumerate(ledger_rows):
        opt = row_choices[ri][chosen[ri]]
        for m in MACHINES:
            if m in opt["loaded"]:
                placements[m].append(device)
        # cross load is performed by the non-source loading machine
        if opt["load_cross"]:
            for m in MACHINES:
                if m in opt["loaded"] and m != lh:
                    load_cross_by_machine[m] += 1
        for ai, processor, ac, lq, _code in opt["picks"]:
            alarm_pick[ai] = (processor, ac, lq)

    # Unknown-device alarms: always process at source, no ledger read.
    assignments: List[Assignment] = []
    for ai, (alarm, source) in enumerate(ordered_alarms):
        device = alarm.device_id
        lh = ledger_source.get(device)
        team = team_by_device.get(device) if lh is not None else None
        if ai in alarm_pick:
            processor, ac, lq = alarm_pick[ai]
        else:
            processor, ac, lq = source, False, False
        loaded_here = _is_loaded_here(placements, device, processor)
        assignments.append(Assignment(
            alarm_id=alarm.alarm_id,
            device_id=device,
            machine=processor,
            team=team,
            ledger_cross=bool(lq),
            alarm_cross=bool(ac),
            source=source,
            ledger_source=lh,
            ledger_loaded=bool(loaded_here),
            ledger_query=bool(lq),
        ))

    detail = {
        "alarm_cross": alarm_cross_total,
        "ledger_cross": load_cross_total + query_cross_total,
        "load_cross": load_cross_total,
        "query_cross": query_cross_total,
    }
    loads = {m: len(placements[m]) for m in MACHINES}

    if total_cross > quota:
        reason = (
            f"额度不足：最少需要跨机读取 {total_cross} 行"
            f"（改派告警正文 {detail['alarm_cross']} 行 + 跨机装载 "
            f"{detail['load_cross']} 行 + 远查台账 {detail['query_cross']} 行），"
            f"本单跨机额度仅 {quota} 行"
        )
        return Plan(
            feasible=False,
            reason=reason,
            assignments=assignments,
            cross_rows=total_cross,
            loads=loads,
            detail=detail,
            placements=placements,
            load_cross_by_machine=load_cross_by_machine,
        )

    return Plan(
        feasible=True,
        reason="",
        assignments=assignments,
        cross_rows=total_cross,
        loads=loads,
        detail=detail,
        placements=placements,
        load_cross_by_machine=load_cross_by_machine,
    )


def _is_loaded_here(placements: Dict[str, List[str]], device: str, machine: str) -> bool:
    return device in placements.get(machine, [])
