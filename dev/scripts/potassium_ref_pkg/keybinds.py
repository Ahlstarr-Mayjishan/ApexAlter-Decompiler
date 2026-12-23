"""Static input registrations, with indexed handler spans and deterministic pages."""
from __future__ import annotations

from bisect import bisect_left, bisect_right

from .luau_parser import lex, SyntaxIssue
from .model import PAGE_BYTES, canonical_site_key, md
from . import privacy


_EXPR_PREV = frozenset(('=', '(', ',', '{', '[', 'return', '..', '+', '-', '*', '/', 'and', 'or', 'not', '==', '~=', '<', '>', '<=', '>='))


def _structure(tokens):
    pairs, stack, blocks = {}, [], []
    for i, t in enumerate(tokens):
        s = t.syntax
        if s in ('(', '[', '{'):
            stack.append(i)
        elif s in (')', ']', '}') and stack:
            j = stack.pop()
            pairs[j] = i
        if s == 'if' and i and tokens[i - 1].syntax in _EXPR_PREV:
            continue  # Luau if-expression: no matching `end`
        if s in ('function', 'if', 'do', 'repeat'):
            blocks.append(i)
        elif s in ('end', 'until') and blocks:
            j = blocks.pop()
            if tokens[j].syntax == 'function':
                pairs[j] = i
    return pairs


def _args(tokens, pairs, start):
    end = pairs.get(start, start)
    out, first, i = [], start + 1, start + 1
    while i < end:
        if tokens[i].syntax == ',':
            out.append((first, i))
            first = i + 1
        i = pairs.get(i, i) + 1
    if first < end:
        out.append((first, end))
    return out


def build_keybinds(export, scripts=None) -> dict:
    """O(source + indexed lookups + output); no per-registration source scans.

    Handler boundaries use balanced Luau blocks, the same inclusive span contract
    as actions.py. Remote edges from the analyzer take precedence over raw call names.
    Unresolved setting references remain symbolic rather than inventing a key.
    """
    rows = {}
    for node in export.scripts:
        text = node.text
        if node.missing or not text or not any(x in text for x in ('BindAction', 'KeyCode', 'Keybind', 'InputBegan', 'InputEnded')):
            continue
        try:
            ts = lex(text)
        except SyntaxIssue:
            continue
        pairs = _structure(ts)
        names = {}
        enums, compares, effects, settings = [], [], [], {}
        calls, prompts, refs = [], [], []
        for i, t in enumerate(ts):
            s = t.syntax
            if s == 'function' and i + 1 < len(ts) and ts[i + 1].kind == 'name':
                names.setdefault(ts[i + 1].value, i)
            if s == '=' and i and i + 1 < len(ts) and ts[i + 1].syntax == 'function':
                names.setdefault(ts[i - 1].value, i + 1)
            if s == 'Enum' and i + 4 < len(ts) and ts[i + 1].syntax == '.' and ts[i + 2].value in ('KeyCode', 'UserInputType') and ts[i + 3].syntax == '.':
                enums.append((i, ts[i + 4].value))
                if i >= 4 and [x.syntax for x in ts[i - 3:i]] == ['.', 'KeyCode', '==']:
                    compares.append((i, ts[i + 4].value))
            if s in ('FireServer', 'InvokeServer', 'SetAttribute') and i and ts[i - 1].syntax == ':':
                value = ts[i - 2].value + ':' + s if i >= 2 else s
                if s == 'SetAttribute' and i + 2 < len(ts) and ts[i + 2].kind == 'string':
                    value = 'attr:' + ts[i + 2].value
                effects.append((i, value))
            if s == '(' and i and ts[i - 1].kind == 'name':
                calls.append(i)
            if s == 'KeyboardKeyCode' and i + 2 < len(ts) and ts[i + 1].syntax == '=':
                prompts.append((i, i + 2))
            if s == '_G' and i + 5 < len(ts) and [x.syntax for x in ts[i:i + 5]] == ['_G', '.', 'Settings', '.', 'Keybinds']:
                stop = i + 5
                if ts[stop].syntax == '.' and stop + 1 < len(ts):
                    stop += 2
                elif ts[stop].syntax == '[' and stop in pairs:
                    stop = pairs[stop] + 1
                else:
                    continue
                label = text[t.start:ts[stop - 1].end]
                refs.append((i, stop, label))
                if stop + 5 < len(ts) and ts[stop].syntax == '=' and ts[stop + 1].syntax == 'Enum':
                    settings[label] = ts[stop + 5].value
        enum_pos = [x[0] for x in enums]
        cmp_pos = [x[0] for x in compares]
        # Convert indexed remote edges to token positions once, then range-join handlers.
        lines = [t.line for t in ts]
        for edge in (scripts or {}).get(node.id, {}).get('remotes', []):
            if edge.get('mode') == 'send':
                target = getattr(export, 'nodes', {}).get(edge.get('target'))
                if target:
                    effects.append((bisect_left(lines, edge.get('line', 0)), canonical_site_key(target.logical)))
        effects.sort()
        effect_pos = [x[0] for x in effects]
        path = canonical_site_key(node.logical)

        def within(items, positions, lo, hi):
            return [v for _, v in items[bisect_left(positions, lo):bisect_right(positions, hi)]]

        def handler(arg):
            a, b = arg
            f = a if ts[a].syntax == 'function' else names.get(ts[a].value)
            return (f, pairs.get(f, f)) if f is not None else (a, a)

        def add(action, keys, state, span, src):
            if action.startswith(('Rbx', 'Freecam')):
                return
            row = {'path': path, 'line': ts[span[0]].line, 'action': action,
                   'keys': sorted(set(keys)) or ['?'], 'state': state,
                   'effects': sorted(set(within(effects, effect_pos, *span))), 'src': src}
            row = privacy.active().scrub_obj(row)
            key = (row['path'], row['line'], row['action'], tuple(row['keys']), row['state'], row['src'], tuple(row['effects']))
            rows.setdefault(key, row)

        for opening in calls:
            method = ts[opening - 1].value
            if method == 'GetKeybindDisplayName':
                continue
            args = _args(ts, pairs, opening)
            if method in ('BindAction', 'BindActionAtPriority') and len(args) >= 4 and ts[args[0][0]].kind == 'string':
                first = 4 if method == 'BindActionAtPriority' else 3
                keys = within(enums, enum_pos, args[first][0], pairs.get(opening, opening)) if len(args) > first else []
                add(ts[args[0][0]].value, keys, '?', handler(args[1]), 'cas')
            elif method in ('Connect', 'Once', 'ConnectParallel') and opening >= 4 and ts[opening - 3].value in ('InputBegan', 'InputEnded') and args:
                span = handler(args[0])
                keys = within(compares, cmp_pos, *span)
                if keys:
                    add(ts[opening - 3].value, keys, ts[opening - 3].value[5:], span, 'uis')
            else:
                literals = [ts[a].value for a, b in args if b == a + 1 and ts[a].kind == 'string']
                funcs = [(a, b) for a, b in args if ts[a].syntax == 'function' or (b == a + 1 and ts[a].value in names)]
                tables = []
                for a, b in args:
                    if ts[a].syntax == '{' and a in pairs:
                        values = [ts[c].value for c, d in _args(ts, pairs, a) if d == c + 1 and ts[c].kind == 'string']
                        if values:
                            tables.append(values)
                if literals and funcs and tables:
                    add(literals[0], tables[0], ', '.join(tables[1]) if len(tables) > 1 else '?', handler(funcs[-1]), 'wrap')
        for i, stop, label in refs:
            add(label, [settings.get(label, label)], '?', (i, i), 'setting')
        ref_by_pos = {a: label for a, b, label in refs}
        for i, rhs in prompts:
            key = within(enums, enum_pos, rhs, min(rhs + 4, len(ts) - 1))
            ref = ref_by_pos.get(rhs)
            add(ts[i - 2].value if i >= 2 else 'Prompt', key or [settings.get(ref, ref or '?')], '?', (i, i), 'prompt')
    ordered = [rows[k] for k in sorted(rows)]
    def device_only(row):
        return all(k == 'Touch' or k.startswith(('Gamepad', 'Button', 'DPad', 'Thumbstick')) for k in row['keys'])
    collapsed = sum(device_only(r) for r in ordered)
    return {'rows': [r for r in ordered if not device_only(r)], 'deviceOnlyCount': collapsed}


def render_keybinds_markdown(table, bounded_preview):
    rows = table.get('rows', [])
    header = '| Action | Key(s) | State | Handler file:line | Remote/attr | Src |\n|---|---|---|---|---|---|\n'
    prefix = ('# Keybinds\n\n[Interaction Surface](INTERACTION-SURFACE.md). Static evidence; ? = unresolved.\n\n'
              f"{len(rows)} row(s); {table.get('deviceOnlyCount', 0)} touch/gamepad-only registration(s) collapsed.\n\n")
    entries = ['| ' + ' | '.join(md(str(v)) for v in (r['action'], ', '.join(r['keys']), r['state'], f"{r['path']}:{r['line']}", ', '.join(r['effects']), r['src'])) + ' |' for r in rows]
    if not rows:
        return bounded_preview(prefix, ['No keybinds found in available source.']), {}
    # Each physical row is bounded too: large symbolic expressions cannot break a page.
    entries = [e if len(e.encode('utf-8')) < 7000 else e.encode('utf-8')[:6800].decode('utf-8', 'ignore') + ' ... |' for e in entries]
    chunks, current, size = [], [], 0
    for entry in entries:
        n = len((entry + '\n').encode('utf-8'))
        if current and size + n > PAGE_BYTES - 1500:
            chunks.append(current)
            current, size = [], 0
        current.append(entry)
        size += n
    if current:
        chunks.append(current)
    pages = {}
    # Linked chain keeps the index bounded even for arbitrarily many pages.
    for i, chunk in enumerate(chunks[1:], 1):
        nav = '[Keybinds](../KEYBINDS.md)'
        if i < len(chunks) - 1:
            nav += f' · [Next](page-{i + 1}.md)'
        pages[f'keybinds/page-{i}.md'] = bounded_preview(f'# Keybinds — page {i}\n\n{nav}\n\n' + header, chunk)
    if pages:
        prefix += f"[Overflow: {len(pages)} page(s)](keybinds/page-1.md).\n\n"
    return bounded_preview(prefix + header, chunks[0]), pages
