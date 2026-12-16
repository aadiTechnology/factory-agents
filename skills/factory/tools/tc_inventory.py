"""Inventory of every control in a factory mockup (requirements.html), per role, screen and state.

Usage:  python tc_inventory.py spec/requirements.html spec/.work/inventory.json

It opens the mockup in Chrome (headless), reads its page contract (window.__mock: roles, screens,
states, reset(), login(roleId), open(screenId), setState(stateId)), signs in as every role, opens
every screen and every declared state, and lists every control: buttons, links, menu items, tabs,
dropdowns with all options and the default, inputs with their limits, checkboxes, radios, tables
with their columns, counts and calculated values (data-calc), messages (data-msg) and empty states
(data-empty), with whether each control is enabled in that state.

Exit codes: 0 inventory written; 2 the mockup breaks the page contract (the problems are printed and
saved in the output under "problems"); 1 the tool itself could not run (missing file, no browser).
Uses the installed Chrome (channel "chrome"); set TC_BROWSER_CHANNEL="" to use Playwright's Chromium.
"""
import json
import os
import pathlib
import sys

COLLECT_JS = r"""
(screenId) => {
  const vis = (el) => { if (!el) return false; const s = getComputedStyle(el); if (s.display === 'none' || s.visibility === 'hidden') return false; const r = el.getBoundingClientRect(); return r.width > 0 || r.height > 0 || el.getClientRects().length > 0; };
  const text = (el) => (el.getAttribute('aria-label') || el.innerText || el.value || el.getAttribute('title') || el.getAttribute('placeholder') || '').replace(/\s+/g, ' ').trim().slice(0, 120);
  const labelOf = (el) => {
    if (el.id) { const l = document.querySelector(`label[for="${CSS.escape(el.id)}"]`); if (l) return l.innerText.replace(/\s+/g, ' ').trim().slice(0, 120); }
    const p = el.closest('label'); if (p) return p.innerText.replace(/\s+/g, ' ').trim().slice(0, 120);
    return el.getAttribute('aria-label') || el.getAttribute('placeholder') || el.name || '';
  };
  const screen = document.querySelector(`[data-screen="${CSS.escape(screenId)}"]`);
  const roots = [];
  if (screen && vis(screen)) roots.push(['screen', screen]);
  document.querySelectorAll('[data-nav]').forEach((n) => vis(n) && roots.push(['nav', n]));
  document.querySelectorAll('[role="dialog"], [data-dialog], dialog[open]').forEach((d) => vis(d) && roots.push(['dialog', d]));
  const seen = new Map(), problems = [], calcs = [], msgs = [], empties = [];
  const kindOf = (el) => {
    const t = el.tagName.toLowerCase(), r = el.getAttribute('role');
    if (r === 'menuitem' || (el.closest('[data-nav]') && (t === 'a' || t === 'button'))) return 'menu';
    if (r === 'tab') return 'tab';
    if (t === 'select') return 'select';
    if (t === 'textarea') return 'textarea';
    if (t === 'input') { const ty = (el.type || 'text').toLowerCase(); return ty === 'checkbox' ? 'checkbox' : ty === 'radio' ? 'radio' : (ty === 'submit' || ty === 'button' || ty === 'reset') ? 'button' : 'input'; }
    if (t === 'table') return 'table';
    if (t === 'a') return 'link';
    return 'button';
  };
  const SEL = 'button, a[href], [role="button"], [role="menuitem"], [role="tab"], select, input:not([type="hidden"]), textarea, table';
  for (const [area, root] of roots) {
    for (const el of root.querySelectorAll(SEL)) {
      if (!vis(el) && el.tagName !== 'INPUT') continue;
      if (el.tagName === 'INPUT' && !vis(el) && !(el.type === 'radio' || el.type === 'checkbox')) continue;
      const kind = kindOf(el), id = el.getAttribute('data-testid');
      if (!id) { problems.push(`${kind} "${text(el) || labelOf(el)}" on screen ${screenId}${area !== 'screen' ? ' (' + area + ')' : ''} has no data-testid`); continue; }
      const key = id;
      if (seen.has(key)) { const c = seen.get(key); c.count += 1; if (!el.disabled) c.enabled = true; if (kind === 'radio' && el.value && !c.values.includes(el.value)) c.values.push(el.value); continue; }
      const c = { testid: id, kind, area, label: kind === 'input' || kind === 'select' || kind === 'textarea' || kind === 'checkbox' || kind === 'radio' ? labelOf(el) : text(el), enabled: !el.disabled && el.getAttribute('aria-disabled') !== 'true', count: 1 };
      if (kind === 'select') { c.options = [...el.options].map((o) => ({ value: o.value, text: o.text.trim(), selected: o.defaultSelected })); c.default = (el.options[el.selectedIndex] || {}).value ?? null; c.required = el.required; }
      if (kind === 'input' || kind === 'textarea') { c.type = (el.type || 'text').toLowerCase(); for (const a of ['required', 'min', 'max', 'minlength', 'maxlength', 'pattern', 'step']) { const v = a === 'required' ? el.required : el.getAttribute(a); if (v !== null && v !== false && v !== '') c[a] = v; } c.value = el.value || ''; }
      if (kind === 'checkbox' || kind === 'radio') { c.checked = el.checked; c.name = el.name || ''; c.values = el.value ? [el.value] : []; }
      if (kind === 'table') { c.columns = [...el.querySelectorAll('thead th, tr:first-child th')].map((th) => th.innerText.replace(/\s+/g, ' ').trim()).filter(Boolean); c.rows = el.querySelectorAll('tbody tr').length; }
      seen.set(key, c);
    }
    root.querySelectorAll('[data-calc]').forEach((el) => vis(el) && calcs.push({ name: el.getAttribute('data-calc'), value: el.innerText.replace(/\s+/g, ' ').trim().slice(0, 80) }));
    root.querySelectorAll('[data-msg]').forEach((el) => vis(el) && msgs.push({ name: el.getAttribute('data-msg'), text: el.innerText.replace(/\s+/g, ' ').trim().slice(0, 160) }));
    root.querySelectorAll('[data-empty]').forEach((el) => vis(el) && empties.push({ name: el.getAttribute('data-empty'), text: el.innerText.replace(/\s+/g, ' ').trim().slice(0, 160) }));
  }
  const uniq = (a) => [...new Map(a.map((x) => [x.name, x])).values()];
  return { found: !!(screen && vis(screen)), controls: [...seen.values()], calcs: uniq(calcs), msgs: uniq(msgs), empties: uniq(empties), problems };
}
"""

CONTRACT_JS = r"""
() => {
  const m = window.__mock, p = [];
  if (!m || typeof m !== 'object') return { ok: false, problems: ['window.__mock is missing'] };
  for (const k of ['roles', 'screens', 'states']) if (!Array.isArray(m[k])) p.push(`window.__mock.${k} is missing or not a list`);
  for (const f of ['reset', 'login', 'open', 'setState']) if (typeof m[f] !== 'function') p.push(`window.__mock.${f}() is missing`);
  const pick = (a, keys) => (a || []).map((x) => Object.fromEntries(keys.map((k) => [k, x[k] ?? null])));
  return { ok: !p.length, problems: p, roles: pick(m.roles, ['id', 'code', 'label']), screens: pick(m.screens, ['id', 'code', 'label', 'roles']), states: pick(m.states, ['id', 'screen', 'label', 'roles']) };
}
"""


def main(argv):
    if len(argv) != 3:
        print(__doc__.strip().splitlines()[2].strip())
        return 1
    html, out = pathlib.Path(argv[1]).resolve(), pathlib.Path(argv[2])
    if not html.is_file():
        print(f"Not found: {html}")
        return 1
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("Python package 'playwright' is not installed (pip install playwright).")
        return 1

    channel = os.environ.get("TC_BROWSER_CHANNEL", "chrome")
    problems, views = [], []
    with sync_playwright() as pw:
        try:
            browser = pw.chromium.launch(headless=True, **({"channel": channel} if channel else {}))
        except Exception as e:  # no Chrome: try Playwright's own Chromium
            try:
                browser = pw.chromium.launch(headless=True)
            except Exception:
                print(f"Cannot start a browser: {str(e).splitlines()[0]}. Install Google Chrome, or run: python -m playwright install chromium")
                return 1
        page = browser.new_page(viewport={"width": 1366, "height": 768})
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(html.as_uri())
        page.wait_for_timeout(300)
        c = page.evaluate(CONTRACT_JS)
        if not c["ok"]:
            problems += c["problems"]
            return finish(out, html, c, views, problems, errors)
        roles, screens, states = c["roles"], c["screens"], c["states"]
        for x in roles + screens:
            if not x.get("id") or not x.get("code"):
                problems.append(f"every role and screen in window.__mock needs an id and a code: {x}")
        sids = {s["id"] for s in screens}
        for st in states:
            if st.get("screen") not in sids:
                problems.append(f"state {st.get('id')} names an unknown screen {st.get('screen')}")

        def call(js, *args):
            try:
                return page.evaluate(js, list(args)), None
            except Exception as e:
                return None, str(e).splitlines()[0]

        def go(role, screen, state=None):
            _, err = call("() => window.__mock.reset()")
            if err:
                return None, f"reset() failed: {err}"
            _, err = call("([r]) => window.__mock.login(r)", role)
            if err:
                return None, f"login('{role}') failed: {err}"
            page.wait_for_timeout(50)
            ok, err = call("([s]) => window.__mock.open(s)", screen)
            if err:
                return None, f"open('{screen}') as {role} failed: {err}"
            page.wait_for_timeout(50)
            if state:
                _, err = call("([s]) => window.__mock.setState(s)", state)
                if err:
                    return ok, f"setState('{state}') failed: {err}"
                page.wait_for_timeout(80)
            return ok, None

        for r in roles:
            for s in screens:
                allowed = r["id"] in (s.get("roles") or [])
                ok, err = go(r["id"], s["id"])
                if err:
                    problems.append(err)
                    continue
                if not allowed:
                    if ok is not False:
                        problems.append(f"screen {s['id']} opens for role {r['id']}, which may not use it (open() must return false)")
                    views.append({"role": r["id"], "screen": s["id"], "state": None, "allowed": False, "opened": False})
                    continue
                if ok is False:
                    problems.append(f"screen {s['id']} does not open for role {r['id']}, which may use it")
                    continue
                v = page.evaluate(COLLECT_JS, s["id"])
                if not v["found"]:
                    problems.append(f"no visible element with data-screen=\"{s['id']}\" after open('{s['id']}') as {r['id']}")
                problems += v.pop("problems")
                views.append({"role": r["id"], "screen": s["id"], "state": None, "allowed": True, "opened": True, **v})
                for st in states:
                    if st.get("screen") != s["id"] or (st.get("roles") and r["id"] not in st["roles"]):
                        continue
                    ok, err = go(r["id"], s["id"], st["id"])
                    if err:
                        problems.append(err)
                        continue
                    v = page.evaluate(COLLECT_JS, s["id"])
                    problems += v.pop("problems")
                    views.append({"role": r["id"], "screen": s["id"], "state": st["id"], "allowed": True, "opened": True, **v})
        browser.close()
    return finish(out, html, c, views, sorted(set(problems), key=problems.index), errors)


def finish(out, html, c, views, problems, errors):
    out.parent.mkdir(parents=True, exist_ok=True)
    data = {"source": str(html), "roles": c.get("roles", []), "screens": c.get("screens", []), "states": c.get("states", []),
            "views": views, "problems": problems, "page_errors": errors[:20]}
    out.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    n = sum(len(v.get("controls", [])) for v in views)
    if problems:
        print(f"The mockup breaks the page contract ({len(problems)} problem(s)):")
        for p in problems[:60]:
            print(f"- {p}")
        return 2
    print(f"Inventory written: {len(data['roles'])} roles, {len(data['screens'])} screens, {len(data['states'])} states, {len(views)} views, {n} controls -> {out}")
    if errors:
        print(f"Note: the page logged {len(errors)} script error(s); first: {errors[0][:200]}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
