"""Coverage check for the factory's test cases.

Usage:  python tc_coverage.py spec/.work --cases spec/testcases.xlsx

Reads, from the work folder:
  inventory.json       from tc_inventory.py (roles, screens, states, every control per view)
  coverage-model.json  rules, conditions, calculations, flows, messages, exclusions, questions
  testcase-map.csv     Test Case Id,Coverage Key,Requirement (one row per case, one key per case)
and the test case workbook. It works out every required check, matches the map against it, checks
the writing rules of every case, and writes:
  coverage-matrix.xlsx  sheets Matrix, Summary, Problems
  coverage-gaps.json    {"gaps": [...], "problems": [...], "open_questions": [...], "summary": {...}}

Coverage keys: ROLE|SCREEN|ITEM|CHECK with the role and screen codes from the mockup, for example
  TCH|REP|sel-month|select:2026-08    TCH|MARK|btn-save|click    TCH|MARK|btn-save|disabled:locked
  PAR|MONTH|F01|flow:shows-after      TCH|MARK|view|mobile:no-overlap   PAR|MARK|access|menu-hidden
Exclusion keys may use * as a wildcard in any part.

Exit codes: 0 complete (every check covered or excluded, no problems); 1 gaps or problems remain;
3 only open questions remain (every question in the model needs an "answer").
"""
import csv
import fnmatch
import json
import pathlib
import re
import sys

HEADER = ["Test Case Id", "Test Case Scenario Id", "Test Case Scenario/Description", "Prerequisite",
          "Test Data", "Steps", "Expected Result", "Actual Result", "Status "]
SIZES = {"desktop": "Desktop", "tablet": "Tablet", "mobile": "Mobile"}
SIZE_CHECKS = ["no-overlap", "no-cutoff", "buttons-reachable", "menu-usable", "info-visible", "scrolling"]
TECH_WORDS = ["database", "api", "element", "dom", "test id", "testid", "data-testid", "request", "backend",
              "json", "endpoint", "selector", "html", "css", "javascript", "server", "query"]
CHECK_WORDS = {
    "click": "Verify {label}", "view": "Verify {label} is shown", "default": "Verify default of {label}",
    "valid": "Verify valid entry in {label}", "empty": "Verify {label} cannot be left empty",
    "check": "Verify ticking {label}", "uncheck": "Verify unticking {label}", "columns": "Verify columns of {label}",
}


def load(work):
    inv_f, model_f, map_f = work / "inventory.json", work / "coverage-model.json", work / "testcase-map.csv"
    missing = [f.name for f in (inv_f, model_f, map_f) if not f.is_file()]
    if missing:
        print(f"Missing in {work}: {', '.join(missing)}")
        sys.exit(1)
    inv = json.loads(inv_f.read_text(encoding="utf-8"))
    model = json.loads(model_f.read_text(encoding="utf-8"))
    rows = []
    with map_f.open(encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f):
            rows.append({k.strip(): (v or "").strip() for k, v in r.items() if k})
    return inv, model, rows


def required_checks(inv, model):
    """Every check the cases must cover: {key: {role, screen, item, check, label, source}}."""
    rc = {r["id"]: r["code"] for r in inv["roles"]}
    sc = {s["id"]: s["code"] for s in inv["screens"]}
    sl = {s["id"]: s.get("label") or s["id"] for s in inv["screens"]}
    req = {}

    def add(role, screen, item, check, label="", source="mockup"):
        if role not in rc or screen not in sc:
            return
        key = f"{rc[role]}|{sc[screen]}|{item}|{check}"
        req.setdefault(key, {"key": key, "role": role, "screen": screen, "item": item, "check": check,
                             "label": label or item, "source": source})

    base = {}  # (role, screen) -> {testid: control} in the screen's normal state
    for v in inv["views"]:
        if not v.get("allowed"):
            add(v["role"], v["screen"], "access", "menu-hidden", sl[v["screen"]], "permission")
            add(v["role"], v["screen"], "access", "direct-open", sl[v["screen"]], "permission")
            continue
        if v.get("state") is None:
            base[(v["role"], v["screen"])] = {c["testid"]: c for c in v.get("controls", [])}
    for v in inv["views"]:
        if not v.get("allowed"):
            continue
        role, screen, state = v["role"], v["screen"], v.get("state")
        b = base.get((role, screen), {})
        if state:
            add(role, screen, f"state:{state}", "view", state, "state")
        for c in v.get("controls", []):
            t, k, lab = c["testid"], c["kind"], c.get("label") or c["testid"]
            if c.get("area") == "nav" and state:
                continue  # the menu is checked once per screen
            in_base = t in b
            if state and in_base and b[t].get("enabled") != c.get("enabled"):
                add(role, screen, t, f"{'enabled' if c.get('enabled') else 'disabled'}:{state}", lab, "state")
            if state and in_base:
                continue
            suffix = f"@{state}" if state else ""
            if not c.get("enabled"):
                add(role, screen, t, f"disabled{':' + state if state else ''}", lab, "state")
                continue
            if k in ("button", "link", "menu", "tab"):
                add(role, screen, t, "click" + suffix, lab)
            elif k == "select":
                add(role, screen, t, "default" + suffix, lab)
                for o in c.get("options", []):
                    add(role, screen, t, f"select:{o['value'] or o['text']}" + suffix, f"{lab}: {o['text']}")
            elif k in ("input", "textarea"):
                add(role, screen, t, "valid" + suffix, lab)
                if c.get("required"):
                    add(role, screen, t, "empty" + suffix, lab)
                for a, checks in (("min", ["boundary:min", "boundary:below-min"]), ("max", ["boundary:max", "boundary:above-max"]),
                                  ("minlength", ["length:min", "length:under"]), ("maxlength", ["length:max", "length:over"])):
                    if c.get(a) not in (None, ""):
                        for ch in checks:
                            add(role, screen, t, ch + suffix, f"{lab} ({a} {c[a]})")
                if c.get("pattern") or c.get("type") in ("email", "tel", "url", "number", "date"):
                    add(role, screen, t, "format:invalid" + suffix, lab)
            elif k == "checkbox":
                add(role, screen, t, "check" + suffix, lab)
                add(role, screen, t, "uncheck" + suffix, lab)
            elif k == "radio":
                for val in c.get("values") or [""]:
                    add(role, screen, t, f"choose:{val}" if val else "check", f"{lab} {val}".strip())
            elif k == "table":
                add(role, screen, t, "columns" + suffix, lab)
        for x in v.get("calcs", []):
            add(role, screen, f"calc:{x['name']}", "value", x["name"])
        for x in v.get("msgs", []):
            add(role, screen, f"msg:{x['name']}", "shown", x.get("text") or x["name"])
        for x in v.get("empties", []):
            add(role, screen, f"empty:{x['name']}", "shown", x.get("text") or x["name"])
    # screen sizes, once per screen and role
    for (role, screen), controls in base.items():
        kinds = {c["kind"] for c in controls.values()}
        extra = (["dropdowns"] if "select" in kinds else []) + (["tables-readable"] if "table" in kinds else []) + \
                (["forms-fit"] if kinds & {"input", "textarea", "checkbox", "radio"} else [])
        for size in SIZES:
            for ch in SIZE_CHECKS + extra:
                add(role, screen, "view", f"{size}:{ch}", sl[screen], "screen size")
    # the coverage model
    roles_all = list(rc)
    for r in model.get("rules", []):
        for role in r.get("roles") or roles_all:
            for ch in r.get("checks") or ["positive"]:
                add(role, r.get("screen"), r["id"], f"rule:{ch}", r.get("text", r["id"]), r.get("source", "brief"))
    for cnd in model.get("conditions", []):
        for side in ("enabled", "disabled"):
            if cnd.get(f"{side}_when"):
                add(cnd.get("role"), cnd.get("screen"), cnd.get("control") or cnd["id"], f"{cnd['id']}:{side}", cnd.get(f"{side}_when"), cnd.get("source", "brief"))
    for k in model.get("calculations", []):
        for role in k.get("roles") or roles_all:
            for ex in k.get("examples") or [{"id": "normal"}]:
                add(role, k.get("screen"), k["id"], f"calc:{ex['id']}", f"{k.get('name', k['id'])}: {ex.get('note', ex['id'])}", k.get("source", "brief"))
    for fl in model.get("flows", []):
        to = fl.get("to") or {}
        for ch in fl.get("checks") or ["shows-after"]:
            add(to.get("role"), to.get("screen"), fl["id"], f"flow:{ch}", fl.get("expect", fl["id"]), fl.get("source", "brief"))
    for m in model.get("messages", []):
        for role in m.get("roles") or roles_all:
            add(role, m.get("screen"), m["id"], "msg:shown", m.get("text", m["id"]), m.get("source", "brief"))
    return req


def suggest(r):
    ch, lab = r["check"], r["label"]
    if r["item"] == "view" and ":" in ch:
        size, what = ch.split(":", 1)
        return f"Verify {what.replace('-', ' ')} on {lab} in {SIZES.get(size, size)} view"
    if r["item"] == "access":
        return f"Verify {lab} is not available" + (" from the menu" if ch == "menu-hidden" else " by its address")
    if ch.startswith("select:"):
        return f"Verify option {lab.split(': ', 1)[-1]} in {lab.split(': ', 1)[0]}"
    if ch.startswith("disabled"):
        return f"Verify {lab} is disabled"
    if ch.startswith("enabled"):
        return f"Verify {lab} is enabled"
    if ch.startswith(("boundary:", "length:")):
        return f"Verify {ch.split(':', 1)[1].replace('-', ' ')} value in {lab}"
    if ch.startswith("format:"):
        return f"Verify wrong format in {lab}"
    if ch.startswith("rule:"):
        return f"Verify {lab} ({ch[5:]})"
    if ch.startswith(("calc:", "flow:")) or ch == "msg:shown" or ch == "shown" or ch == "value":
        return f"Verify {lab}"
    base = ch.split("@", 1)[0]
    return CHECK_WORDS.get(base, "Verify {label}").format(label=lab)


def read_cases(path, role_by_label, problems):
    cases = {}
    try:
        import openpyxl
    except ImportError:
        problems.append("Python package openpyxl is not installed: the workbook cannot be checked.")
        return cases
    if not path.is_file():
        problems.append(f"The workbook {path} does not exist.")
        return cases
    wb = openpyxl.load_workbook(path, data_only=True)
    for ws in wb.worksheets:
        head = [(ws.cell(1, i + 1).value or "") for i in range(len(HEADER))]
        if [str(h) for h in head] != HEADER:
            problems.append(f"Sheet '{ws.title}': the header row must be exactly: {' | '.join(HEADER)}")
            continue
        if ws.title not in role_by_label:
            problems.append(f"Sheet '{ws.title}' is not named as a role on screen ({', '.join(role_by_label)}).")
        col = {h.strip(): i for i, h in enumerate(HEADER)}
        for row in ws.iter_rows(min_row=2, values_only=True):
            cells = [("" if v is None else str(v).strip()) for v in (list(row) + [None] * len(HEADER))[:len(HEADER)]]
            cid = cells[col["Test Case Id"]]
            if not cid:
                continue  # a "Feature: ... | Screen: ..." heading row
            if cid in cases:
                problems.append(f"{cid}: the Test Case Id is used twice (sheets '{cases[cid]['sheet']}' and '{ws.title}').")
                continue
            cases[cid] = {"sheet": ws.title, "role": role_by_label.get(ws.title), "title": cells[col["Test Case Scenario/Description"]],
                          "pre": cells[col["Prerequisite"]], "steps": cells[col["Steps"]], "expected": cells[col["Expected Result"]],
                          "scenario": cells[col["Test Case Scenario Id"]], "all": " ".join(cells)}
    return cases


def writing_problems(cid, c):
    p = []
    title = c["title"]
    if not title.startswith("Verify"):
        p.append(f"{cid}: the title must start with 'Verify'.")
    if len(title.split()) > 12:
        p.append(f"{cid}: the title has {len(title.split())} words (at most 12).")
    if not c["pre"]:
        p.append(f"{cid}: the Prerequisite is empty.")
    exp = c["expected"]
    if not exp:
        p.append(f"{cid}: the Expected Result is empty.")
    elif "\n" in exp or len([s for s in re.split(r"(?<=[.!?])\s+", exp) if s.strip()]) > 1:
        p.append(f"{cid}: the Expected Result must be one line with one outcome.")
    steps = [s for s in re.split(r"\s*(?=\b\d+\.)", c["steps"]) if s.strip()] if c["steps"] else []
    if not steps:
        p.append(f"{cid}: there are no Steps.")
    elif len([s for s in steps if not re.search(r"\b(confirm|ok|yes)\b", s, re.I)]) > 3:
        p.append(f"{cid}: more than 3 steps (besides Confirm): split the case.")
    if re.search(r"\bsame as\b", c["all"], re.I):
        p.append(f"{cid}: write everything out; 'same as' is not allowed.")
    text = f"{title} {c['pre']} {c['steps']} {exp}".lower()
    found = [w for w in TECH_WORDS if re.search(rf"\b{re.escape(w)}\b", text)]
    if found:
        p.append(f"{cid}: technical words a non-technical reader would not know: {', '.join(found)}.")
    return p


def main(argv):
    args = argv[1:]
    if not args or "--cases" not in args or args.index("--cases") + 1 >= len(args):
        print("Usage: python tc_coverage.py spec/.work --cases spec/testcases.xlsx")
        return 1
    cases_path = pathlib.Path(args[args.index("--cases") + 1])
    work = pathlib.Path([a for i, a in enumerate(args) if a != "--cases" and (i == 0 or args[i - 1] != "--cases")][0])
    inv, model, maprows = load(work)
    req = required_checks(inv, model)
    problems = []
    role_by_label = {r.get("label") or r["id"]: r["id"] for r in inv["roles"]}
    code_to_role = {r["code"]: r["id"] for r in inv["roles"]}

    # exclusions
    excl = []
    for e in model.get("exclusions", []):
        if not str(e.get("reason", "")).strip():
            problems.append(f"Exclusion {e.get('key')}: give a one-sentence reason.")
        else:
            excl.append(e)
    # the map
    by_key, seen_ids = {}, set()
    for r in maprows:
        cid, key = r.get("Test Case Id", ""), r.get("Coverage Key", "")
        if not cid or not key:
            problems.append(f"testcase-map.csv: a row without Test Case Id or Coverage Key: {r}")
            continue
        if cid in seen_ids:
            problems.append(f"{cid}: listed twice in testcase-map.csv (one case, one key).")
            continue
        seen_ids.add(cid)
        if not r.get("Requirement"):
            problems.append(f"{cid}: the Requirement column is empty in testcase-map.csv.")
        if key not in req:
            problems.append(f"{cid}: the key {key} is not a required check (see coverage-matrix.xlsx for the keys).")
            continue
        by_key.setdefault(key, []).append(cid)
    # the workbook
    cases = read_cases(cases_path, role_by_label, problems)
    for cid, c in cases.items():
        problems += writing_problems(cid, c)
        if cid not in seen_ids:
            problems.append(f"{cid}: not in testcase-map.csv.")
    for r in maprows:
        cid, key = r.get("Test Case Id", ""), r.get("Coverage Key", "")
        if cid and cid not in cases and cases:
            problems.append(f"{cid}: in testcase-map.csv but not in the workbook.")
        if cid in cases and key in req and cases[cid]["role"] and code_to_role.get(key.split("|")[0]) != cases[cid]["role"]:
            problems.append(f"{cid}: is on sheet '{cases[cid]['sheet']}' but its key {key} belongs to another role.")
    # duplicates within a sheet
    sig = {}
    for cid, c in cases.items():
        s = (c["sheet"], c["pre"].lower(), c["steps"].lower(), c["expected"].lower())
        if s in sig:
            problems.append(f"{cid}: duplicate of {sig[s]} on sheet '{c['sheet']}'.")
        else:
            sig[s] = cid

    matrix, gaps = [], []
    for key, r in sorted(req.items()):
        ex = next((e for e in excl if fnmatch.fnmatchcase(key, e["key"])), None)
        cids = by_key.get(key, [])
        status = "covered" if cids else "excluded" if ex else "gap"
        matrix.append({**r, "status": status, "cases": ", ".join(cids), "reason": ex["reason"] if ex and not cids else ""})
        if status == "gap":
            gaps.append({"key": key, "role": r["role"], "screen": r["screen"], "item": r["item"], "check": r["check"],
                         "source": r["source"], "suggested_title": suggest(r)})
    open_q = [q for q in model.get("questions", []) if not str(q.get("answer", "")).strip()]
    summary = {"required": len(req), "covered": sum(m["status"] == "covered" for m in matrix),
               "excluded": sum(m["status"] == "excluded" for m in matrix), "gaps": len(gaps),
               "problems": len(problems), "open_questions": len(open_q), "cases": len(cases)}
    (work / "coverage-gaps.json").write_text(json.dumps({"summary": summary, "gaps": gaps, "problems": problems,
                                                          "open_questions": open_q}, indent=2, ensure_ascii=False), encoding="utf-8")
    write_matrix(work / "coverage-matrix.xlsx", matrix, summary, problems)

    print(f"Checks: {summary['required']} required, {summary['covered']} covered, {summary['excluded']} not applicable, "
          f"{summary['gaps']} gaps. Cases: {summary['cases']}. Problems: {len(problems)}. Open questions: {len(open_q)}.")
    for p in problems[:40]:
        print(f"- {p}")
    if len(problems) > 40:
        print(f"... and {len(problems) - 40} more in coverage-gaps.json")
    if gaps or problems:
        return 1
    return 3 if open_q else 0


def write_matrix(path, matrix, summary, problems):
    try:
        import openpyxl
        from openpyxl.styles import Font
    except ImportError:
        return
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Matrix"
    cols = ["key", "role", "screen", "item", "check", "label", "source", "status", "cases", "reason"]
    ws.append([c.title() for c in cols])
    for m in matrix:
        ws.append([m.get(c, "") for c in cols])
    for c in ws[1]:
        c.font = Font(bold=True)
    ws.freeze_panes = "A2"
    s = wb.create_sheet("Summary")
    for k, v in summary.items():
        s.append([k.replace("_", " ").title(), v])
    p = wb.create_sheet("Problems")
    p.append(["Problem"])
    for x in problems:
        p.append([x])
    try:
        wb.save(path)
    except PermissionError:
        wb.save(path.with_name(path.stem + "-new.xlsx"))


if __name__ == "__main__":
    sys.exit(main(sys.argv))
