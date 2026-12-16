"""Command-list execution, texture slot state, cutouts, and variant harvesting."""
from __future__ import annotations

from dataclasses import dataclass
from dataclasses import field
from itertools import product
import re
from typing import Any

from studio.pipeline.efmi.component_scan import PASS_THROUGH_DRAW_RE
from studio.pipeline.efmi.component_scan import resolve_section_name
from studio.pipeline.efmi.expressions import eval_condition_default
from studio.pipeline.efmi.expressions import eval_default_expression
from studio.pipeline.efmi.model import ComponentDef
from studio.pipeline.efmi.model import ConditionExpr
from studio.pipeline.efmi.model import DrawRange
from studio.pipeline.efmi.model import IniSection
from studio.pipeline.efmi.visibility import default_condition_visible
from studio.pipeline.efmi.visibility import is_runtime_scope_variable

PS_SLOT_TO_KIND: dict[str, str] = {
    'ps-t0': 'Diffuse',
    'ps-t1': 'NormalMap',
    'ps-t2': 'LightMap',
    'ps-t3': 'LightMap',
    'ps-t4': 'Mask',
    'ps-t19': 'Emissive',
    'ps-t20': 'Emissive',
    'ps-t22': 'Emissive',
}

_COLOR_CONDITION_RE = re.compile(
    r'\$(\w*(?:color|makeup|style|variant)\w*)\s*==\s*(-?\d+)', re.IGNORECASE
)
_COLOR_CONDITION_NEGATED_RE = re.compile(
    r'!\(\s*\$(\w*(?:color|makeup|style|variant)\w*)\s*==\s*(-?\d+)\s*\)',
    re.IGNORECASE,
)
_REF_KW = r'(?:(?:ref|res|reference)\s+)?'
_ATOM_EQ_RE = re.compile(r'^\(?\s*(\$[\\\w]+)\s*==\s*(-?\d+)\s*\)?$')
_VAR_ASSIGN_RE = re.compile(r'^(?:local\s+)?\$([\\\w]+)\s*=\s*(-?\d+)\s*$', re.IGNORECASE)
_VAR_TOKEN_RE = re.compile(r'\$([\\\w]+)')
_CUTOUT_SLOTS = frozenset({'ps-t61', 'ps-t116'})

# ``Alias !== null``: a test on whether a resource alias is bound.
_ALIAS_NULL_TEST_RE = re.compile(
    r'\b(Resource\w+)\s*(!?==+)\s*null\b', re.IGNORECASE
)
# ``Alias = ref ResourceX`` / ``Alias = ResourceX`` / ``Alias = null``: a named
# slot holding a texture until a helper binds it to ``ps-tN``.
_RESOURCE_ALIAS_ASSIGN_RE = re.compile(
    rf'^(Resource[^\s=;\\]+)\s*=\s*{_REF_KW}(Resource[^\s;]+|null)\s*$',
    re.IGNORECASE,
)
_POOL_COPY_RE = re.compile(
    r'^(Pool\w+)\s*\[[^\]]*\]\s*=\s*copy\s+(Resource[^\s,;]+)', re.IGNORECASE
)
_SMALL_INT_ASSIGN_RE = re.compile(r'^\$[A-Za-z0-9_]+\s*=\s*(\d+)\s*$')


def scan_pool_copy_initializers(sections, components) -> tuple[dict, dict]:
    """Pre-scan ``PoolNNN[...] = copy ResourceX`` initializers.

    EFMI shape-key pipelines copy each component's rest vertex data into
    RWBuffer pool elements and then bind ``vb0 = ref Pool008[$v021]`` at draw
    time; the pool element itself has no CPU-side bytes, so the draw must fall
    back to the copied source resource.  Initializer blocks set a
    small-integer variable to the component id immediately before each copy
    (e.g. ``$v004 = 3`` for component 3), which we track per section in line
    order.  Returns ``(pool_copies, pool_first_copy)`` mapping
    ``(pool, component_id) -> resource`` and ``pool -> first resource``.
    """
    pool_copies: dict[tuple[str, int], str] = {}
    pool_first_copy: dict[str, str] = {}
    for init_sec in sections:
        last_ints: list[int] = []
        for raw in init_sec.lines:
            line = raw.split(';', 1)[0].strip()
            si = _SMALL_INT_ASSIGN_RE.match(line)
            if si:
                last_ints.append(int(si.group(1)))
                if len(last_ints) > 4:
                    last_ints.pop(0)
                continue
            pm = _POOL_COPY_RE.match(line)
            if not pm:
                continue
            pool_name = pm.group(1).casefold()
            copy_res = pm.group(2)
            pool_first_copy.setdefault(pool_name, copy_res)
            for hint in reversed(last_ints):
                key = (pool_name, hint)
                if key not in pool_copies and hint in components:
                    pool_copies[key] = copy_res
                    break
    return pool_copies, pool_first_copy


def make_pool_copy_resolver(sections, components):
    """Build a ``resolve_pool_copy(pool_name, component_id)`` closure."""
    pool_copies, pool_first_copy = scan_pool_copy_initializers(sections, components)

    def resolve_pool_copy(pool_name: str, cid: int) -> str | None:
        key = (pool_name.casefold(), cid)
        if key in pool_copies:
            return pool_copies[key]
        return pool_first_copy.get(pool_name.casefold())

    return resolve_pool_copy


def _strip_parens(text: str) -> str:
    """Strip balanced enclosing parentheses."""
    s = str(text or '').strip()
    while len(s) >= 2 and s[0] == '(' and s[-1] == ')':
        depth = 0
        wraps = True
        for idx, ch in enumerate(s):
            if ch == '(':
                depth += 1
            elif ch == ')':
                depth -= 1
                if depth == 0 and idx < len(s) - 1:
                    wraps = False
                    break
        if wraps and depth == 0:
            s = s[1:-1].strip()
        else:
            break
    return s


def _split_top_and(expr: str) -> list[str]:
    """Split top-level ``&&`` conjunctions outside parentheses."""
    parts: list[str] = []
    depth = 0
    start = 0
    idx = 0
    while idx < len(expr):
        ch = expr[idx]
        if ch == '(':
            depth += 1
        elif ch == ')':
            depth = max(0, depth - 1)
        elif depth == 0 and expr.startswith('&&', idx):
            part = expr[start:idx].strip()
            if part:
                parts.append(part)
            idx += 2
            start = idx
            continue
        idx += 1
    tail = expr[start:].strip()
    if tail:
        parts.append(tail)
    return parts


def _split_top_or(expr: str) -> list[str]:
    """Split top-level ``||`` disjunctions outside parentheses."""
    parts: list[str] = []
    depth = 0
    start = 0
    idx = 0
    while idx < len(expr):
        ch = expr[idx]
        if ch == '(':
            depth += 1
        elif ch == ')':
            depth = max(0, depth - 1)
        elif depth == 0 and expr.startswith('||', idx):
            part = expr[start:idx].strip()
            if part:
                parts.append(part)
            idx += 2
            start = idx
            continue
        idx += 1
    tail = expr[start:].strip()
    if tail:
        parts.append(tail)
    return parts


def _eval_sc(expr: str, values: dict) -> bool | None:
    """Three-valued evaluation with ``&&``/``||`` short-circuiting.

    Unlike :func:`eval_condition_default`, a conjunction with one definitely
    false term is false even when sibling terms are unknowable (runtime probes
    such as ``ps->cb_size``).  Variables resolve only from ``values`` — callers
    pass just the command-list-tracked assignments so user switch defaults
    never collapse runtime variant branches.
    """
    text = str(expr or '').strip()
    if not text:
        return None
    stripped = _strip_parens(text)
    if stripped != text and stripped:
        return _eval_sc(stripped, values)
    or_parts = _split_top_or(text)
    if len(or_parts) > 1:
        verdicts = [_eval_sc(part, values) for part in or_parts]
        if any(v is True for v in verdicts):
            return True
        if all(v is False for v in verdicts):
            return False
        return None
    and_parts = _split_top_and(text)
    if len(and_parts) > 1:
        verdicts = [_eval_sc(part, values) for part in and_parts]
        if any(v is False for v in verdicts):
            return False
        if all(v is True for v in verdicts):
            return True
        return None
    vars_in = re.findall(r'\$[\\\w]+', text)
    if vars_in:
        values_cf = {str(k).casefold() for k in values}

        def _resolvable(name: str) -> bool:
            if name in values or name.casefold() in values_cf:
                return True
            if '\\' in name:
                leaf = '$' + name.rsplit('\\', 1)[-1]
                if leaf in values or leaf.casefold() in values_cf:
                    return True
            return False

        if any(not _resolvable(v) for v in vars_in):
            return None
    return eval_condition_default(text, values)


def _conjunction_equalities(expr: str) -> dict[str, int] | None:
    """Return ``{var_cf: int_val}`` if ``expr`` is a pure conjunction of ``$v == N``."""
    stripped = _strip_parens(expr)
    if '||' in stripped:
        return None
    terms = _split_top_and(stripped)
    if not terms:
        return None
    mapping: dict[str, int] = {}
    for term in terms:
        m = _ATOM_EQ_RE.fullmatch(_strip_parens(term))
        if not m:
            return None
        mapping[m.group(1).casefold()] = int(m.group(2))
    return mapping


def _arm_contradicts_prior(prior_arm: str, current_eqs: dict[str, int] | None) -> bool:
    """Return True when ``current_eqs`` logically entails ``!(prior_arm)``."""
    if not current_eqs:
        return False
    prior_eqs = _conjunction_equalities(prior_arm)
    if not prior_eqs:
        return False
    if not set(prior_eqs).issubset(current_eqs):
        return False
    return any(prior_eqs[var] != current_eqs[var] for var in prior_eqs)


def compose_branch_condition(
    prior_arms: list[str], current_arm: str | None
) -> str:
    """Build exact branch condition ``!(A1) && !(A2) && B`` with sound pruning."""
    current_clean = str(current_arm).strip() if current_arm is not None else None
    current_eqs = (
        _conjunction_equalities(current_clean)
        if current_clean is not None
        else None
    )
    negated_terms: list[str] = []
    for arm in prior_arms:
        clean = _strip_parens(arm)
        if not clean:
            continue
        if _arm_contradicts_prior(clean, current_eqs):
            continue
        term = f'!({clean})'
        if term not in negated_terms:
            negated_terms.append(term)
    if current_clean is None:
        return ' && '.join(negated_terms)
    if not negated_terms:
        return current_clean
    wrapped_cur = (
        f'({current_clean})'
        if ('||' in current_clean and not (current_clean.startswith('(') and current_clean.endswith(')')))
        else current_clean
    )
    return ' && '.join([*negated_terms, wrapped_cur])


def simplify_else_over_domain(
    expr: str, switch_domains: dict[str, list[int]]
) -> str:
    """Simplify ``!($v == 0) && !($v == 1)`` to ``$v == 2`` when domain leaves 1 value."""
    terms = _split_top_and(expr)
    if not terms:
        return expr
    var_name = ''
    excluded: set[int] = set()
    for term in terms:
        t = _strip_parens(term)
        if not t.startswith('!'):
            return expr
        inner = _strip_parens(t[1:])
        m = _ATOM_EQ_RE.fullmatch(inner)
        if not m:
            return expr
        if not var_name:
            var_name = m.group(1)
        elif m.group(1).casefold() != var_name.casefold():
            return expr
        excluded.add(int(m.group(2)))
    domain = switch_domains.get(var_name.casefold())
    if not domain:
        return expr
    remaining = [val for val in domain if val not in excluded]
    if len(remaining) == 1:
        return f'{var_name} == {remaining[0]}'
    return expr


@dataclass
class BranchTracker:
    """Stack of active ``if / elif / else / endif`` conditional frames."""

    frames: list[tuple[list[str], str]] = field(default_factory=list)

    def push_if(self, cond: str) -> None:
        self.frames.append(([], cond.strip()))

    def next_elif(self, cond: str) -> None:
        if self.frames:
            priors, cur = self.frames[-1]
            if cur:
                priors.append(cur)
            self.frames[-1] = (priors, cond.strip())

    def next_else(self) -> None:
        if self.frames:
            priors, cur = self.frames[-1]
            if cur:
                priors.append(cur)
            self.frames[-1] = (priors, '')

    def pop_endif(self) -> str:
        if not self.frames:
            return ''
        priors, cur = self.frames.pop()
        return compose_branch_condition(priors, cur if cur else None)

    @property
    def conditions(self) -> list[str]:
        out: list[str] = []
        for priors, cur in self.frames:
            built = compose_branch_condition(priors, cur if cur else None)
            if built:
                out.append(built)
        return out

    def __bool__(self) -> bool:
        return bool(self.frames)


class VariableStateTracker:
    """Branch-aware integer variable state for linear CommandList tracing.

    Integer assignments inside one ``if`` arm must be visible to draws in that
    same arm, but must not leak into sibling arms.  When an arm is the path
    taken at default state, its final assignments remain visible after
    ``endif`` (matching the previous default-state approximation); otherwise
    the pre-branch state is restored.
    """

    def __init__(self, variables: dict[str, int], branches: BranchTracker, defaults: dict | None):
        self.variables = variables
        self.branches = branches
        self.defaults = dict(defaults or {})
        self.frames: list[dict[str, Any]] = []

    def _replace(self, values: dict[str, int]) -> None:
        self.variables.clear()
        self.variables.update(values)

    def push_if(self) -> None:
        self.frames.append({
            'saved': dict(self.variables),
            'default_vars': None,
        })

    def _finish_arm(self) -> None:
        if not self.frames:
            return
        frame = self.frames[-1]
        if _branch_arms_active_at_defaults(
            self.branches, _merged_var_values(self.defaults, self.variables)
        ):
            frame['default_vars'] = dict(self.variables)
        self._replace(frame['saved'])

    def switch_arm(self) -> None:
        self._finish_arm()

    def pop_endif(self) -> None:
        if not self.frames:
            return
        self._finish_arm()
        frame = self.frames.pop()
        self._replace(frame['default_vars'] or frame['saved'])


def _merged_var_values(
    defaults: dict | None, variables: dict[str, int] | None
) -> dict:
    """Combine ``$``-prefixed defaults with walk-tracked ``variables`` (no prefix)."""
    merged = dict(defaults or {})
    for key, value in (variables or {}).items():
        merged['$' + str(key).lstrip('$')] = value
    return merged


def _branch_arms_active_at_defaults(branches, values) -> bool:
    """True when every current arm on the stack is the arm taken at default state.

    ``priors`` holds the preceding ``if``/``elif`` arms of a chain: the current arm
    only executes when all of them are false. The current arm itself must evaluate
    true unless it is an ``else`` arm (empty condition). Unknown runtime probes
    (``ps->cb_size`` etc.) evaluate ``None`` and therefore count as inactive,
    preserving the shader-probe protection this guards against.
    """
    for priors, cur in branches.frames:
        for prior in priors:
            if eval_condition_default(prior, values) is not False:
                return False
        if cur and eval_condition_default(cur, values) is not True:
            return False
    return True


def color_condition(
    condition: str, defaults: dict[str, int | float]
) -> tuple[str, int] | None:
    """Legacy single-variable colour condition helper kept for compatibility."""
    text = _strip_parens(str(condition or ''))
    match = _COLOR_CONDITION_RE.fullmatch(text)
    if match:
        return '$' + match.group(1), int(match.group(2))
    match = _COLOR_CONDITION_NEGATED_RE.fullmatch(text)
    if match:
        variable = '$' + match.group(1)
        excluded = int(match.group(2))
        value = defaults.get(variable)
        if value is None:
            return None
        value = int(value)
        return (variable, value) if value != excluded else None
    return None


# DXGI numeric format ids observed in object-system mods (e.g. Si Ink Mist
# writes ``ps-t17->Format == 99`` instead of the textual DXGI_FORMAT_* name).
# Only entries that influence semantic kind inference need canonical names.
DXGI_NUMERIC_FORMAT_NAMES = {
    28: 'DXGI_FORMAT_R8G8B8A8_UNORM',
    29: 'DXGI_FORMAT_R8G8B8A8_UNORM_SRGB',
    71: 'DXGI_FORMAT_BC1_UNORM',
    72: 'DXGI_FORMAT_BC1_UNORM_SRGB',
    74: 'DXGI_FORMAT_BC2_UNORM',
    75: 'DXGI_FORMAT_BC2_UNORM_SRGB',
    77: 'DXGI_FORMAT_BC3_UNORM',
    78: 'DXGI_FORMAT_BC3_UNORM_SRGB',
    83: 'DXGI_FORMAT_BC5_UNORM',
    84: 'DXGI_FORMAT_BC5_SNORM',
    87: 'DXGI_FORMAT_B8G8R8A8_UNORM',
    91: 'DXGI_FORMAT_B8G8R8A8_UNORM_SRGB',
    95: 'DXGI_FORMAT_BC6H_UF16',
    96: 'DXGI_FORMAT_BC6H_SF16',
    98: 'DXGI_FORMAT_BC7_UNORM',
    99: 'DXGI_FORMAT_BC7_UNORM_SRGB',
}


def normalize_dxgi_format_token(token: str) -> str:
    """Normalize a DXGI format token (textual or numeric) to canonical name."""
    tok = token.strip()
    if tok.isdigit():
        mapped = DXGI_NUMERIC_FORMAT_NAMES.get(int(tok))
        if mapped:
            return mapped
        return f'DXGI_FORMAT_UNKNOWN_{tok}'
    return tok.upper()


def extract_slot_format_hints(cond_stack: list[str]) -> dict[str, str]:
    """Extract ``ps-tN->Format == DXGI_FORMAT_*`` hints from active guards."""
    hints: dict[str, str] = {}
    for cond in cond_stack:
        for fm in re.finditer(
            r'(ps-t\d+)->Format\s*==\s*(DXGI_FORMAT_[A-Z0-9_]+|\d+)',
            cond,
            re.IGNORECASE,
        ):
            hints[fm.group(1).lower()] = normalize_dxgi_format_token(fm.group(2))
    return hints


def _format_bound_material_slots(
    guard: str,
    slots: dict[str, tuple[str, str]],
    changes: dict[str, str],
) -> dict[str, tuple[str, str]]:
    """Find texture assignments backed by a positive format test in this arm."""
    if '$' in guard or _eval_sc(guard, {}) is False:
        return {}
    formats = {
        'Diffuse': 'DXGI_FORMAT_BC7_UNORM_SRGB',
        'LightMap': 'DXGI_FORMAT_BC7_UNORM',
        'NormalMap': 'DXGI_FORMAT_BC5_UNORM',
    }
    hints = extract_slot_format_hints([
        _strip_parens(term) for term in _split_top_and(_strip_parens(guard))
        if re.fullmatch(
            r'ps-t\d+->Format\s*==\s*(?:DXGI_FORMAT_[A-Z0-9_]+|\d+)',
            _strip_parens(term), re.IGNORECASE,
        )
    ])
    bindings = {}
    for slot, (kind, resource) in slots.items():
        if kind not in formats or changes.get(kind) != resource or hints.get(slot) != formats[kind]:
            continue
        if kind in bindings:
            return {}
        bindings[kind] = (slot, resource)
    return bindings


def _switch_arm_bindings(
    arms: list[tuple[str, dict[str, str]]],
    saved: dict[str, str],
    outer_conditions: list[str],
    saw_else: bool,
    switch_domains_cf: dict[str, list[int]],
    dynamic_cf: set[str],
) -> dict[str, dict[str, str]]:
    """Fold the arms of a user-switch block into ``{condition: {key: value}}`` entries.

    ``arms`` are ``(branch condition, net change)`` pairs where an empty value
    clears the key and ``saved`` is the state on block entry.  The same merge
    serves texture kinds and resource aliases.  Without an ``else`` the states
    matching no arm get a complementary entry restoring ``saved``; keys that do
    not vary between arms are dropped, except that a repeated value is still
    recorded so that the neighbours' values do not leak into it.
    """
    if not arms or not all(
        _is_user_switch_branch(c, switch_domains_cf, dynamic_cf) for c, _ in arms if c
    ):
        return {}
    non_empty_arms = [(c, d) for c, d in arms if d]
    all_arms = list(arms)
    if not saw_else:
        comp_cond = simplify_else_over_domain(
            compose_branch_condition([c for c, _ in all_arms], None),
            switch_domains_cf,
        )
        comp_vars = sorted({v for c, _ in all_arms for v in re.findall(r'\$[\\\w]+', c)})
        is_satisfiable = True
        if comp_vars and len(comp_vars) <= 4:
            dom_lists: list[list[int]] = []
            for cv in comp_vars:
                dl = switch_domains_cf.get(cv.casefold())
                if dl is None and '\\' in cv:
                    dl = switch_domains_cf.get(
                        ('$' + cv.rsplit('\\', 1)[-1]).casefold()
                    )
                if not dl:
                    dom_lists = []
                    break
                dom_lists.append(dl)
            if dom_lists:
                is_satisfiable = any(
                    eval_condition_default(comp_cond, dict(zip(comp_vars, combo)))
                    is True
                    for combo in product(*dom_lists)
                )
        if is_satisfiable:
            touched = {k for _, d in non_empty_arms for k in d}
            all_arms.append(
                (comp_cond, {k: saved.get(k, '') for k in touched})
            )
    distinct_per_key: dict[str, set[str]] = {}
    for _, delta in all_arms:
        for k, v in delta.items():
            distinct_per_key.setdefault(k, set()).add(v)
    varying = {k for k, vals in distinct_per_key.items() if len(vals) >= 2}
    if varying:
        record_arms, record_keys = all_arms, varying
    else:
        # An independent `if $var == N` chain can repeat the same texture: the
        # arm of the last value then equals the state already applied at
        # defaults and does not vary.  It still has to be recorded, or that
        # value falls through to the vanilla material while its neighbours use
        # the authored texture.
        record_arms = non_empty_arms
        record_keys = {k for _, d in non_empty_arms for k, v in d.items() if v}
    out: dict[str, dict[str, str]] = {}
    for arm_cond, delta in record_arms:
        arm_entry = {k: v for k, v in delta.items() if k in record_keys}
        if not arm_entry:
            continue
        # Nested branches (`if $writing … if $haircolor`) must keep the outer
        # condition; otherwise every outer arm overwrites the inner key and
        # only the default texture survives.
        full_arm_cond = (
            ' && '.join(
                f'({part})'
                for part in [*outer_conditions, *([arm_cond] if arm_cond else [])]
                if part
            )
            if outer_conditions
            else arm_cond
        )
        norm_cond = simplify_else_over_domain(full_arm_cond, switch_domains_cf)
        out.setdefault(norm_cond, {}).update(arm_entry)
    return out


def _is_secondary_filter_slot(slot_tok: str, current_tex: dict[str, str], kind: str) -> bool:
    """Return True when ``ps-t[Filter_*_MaxPot]`` would clobber base ``Diffuse``."""
    if not slot_tok.startswith('ps-t['):
        return False
    low = slot_tok.lower()
    if any(tok in low for tok in ('maxpot', 'max_pot', 'potential', 'variant')):
        return kind in current_tex
    return False


def _infer_ps_slot_kind(
    slot_tok: str,
    resource_name: str,
    condition_stack: list[str],
    infer_texture_kind: Any,
) -> str | None:
    """Infer texture role for ``ps-t*`` via ``infer_texture_kind`` before ``PS_SLOT_TO_KIND``."""
    hints = extract_slot_format_hints(condition_stack)
    hint = hints.get(slot_tok)
    if hint is None:
        owner = getattr(infer_texture_kind, '__self__', None)
        slot_hints = getattr(owner, 'slot_format_hints', None)
        if isinstance(slot_hints, dict):
            hint = slot_hints.get(slot_tok)
    # Non-standard effect-data slots (RabbitFx ps-t14/ps-t15 and friends) carry
    # shader-private data textures.  Their ``ps-tN->Format`` guards describe the
    # pixel format of that data, NOT the semantic role — an SRGB noise/ramp
    # texture is not a Diffuse map.  For slots outside PS_SLOT_TO_KIND, only a
    # name-driven classification is trusted; the bare format hint is not.
    standard_slot = slot_tok in PS_SLOT_TO_KIND
    kind = infer_texture_kind(resource_name, format_hint=hint if standard_slot else None)
    if kind is None and '[' in slot_tok:
        kind = infer_texture_kind(slot_tok)
    if kind is None:
        kind = PS_SLOT_TO_KIND.get(slot_tok)
    return kind


def _is_backup_or_null_resource(name: str) -> bool:
    """Return True when ``name`` is ``null`` or a transient backup/alias slot."""
    low = str(name or '').strip().lower()
    return not low or low == 'null' or any(
        tok in low for tok in ('backup', 'saved', 'slotentry', 'cutoutselected')
    )


def _is_cutout_resource(resource_name: str, slot_tok: str = '') -> bool:
    low = resource_name.lower()
    if any(bad in low for bad in ('backup', 'saved', 'selected', 'outlinemask')):
        return False
    if slot_tok in _CUTOUT_SLOTS:
        return True
    return 'fxmap' in low or 'cutout' in low


def _is_user_switch_branch(
    cond: str,
    switch_domains_cf: dict[str, list[int]],
    dynamic_cf: set[str],
) -> bool:
    """Return True when ``cond`` tests at least one user switch variable."""
    vars_in = re.findall(r'\$[\\\w]+', cond)
    if not vars_in:
        return False
    has_switch = False
    for var in vars_in:
        low = var.casefold()
        leaf_cf = ('$' + var.rsplit('\\', 1)[-1]).casefold() if '\\' in var else low
        if is_runtime_scope_variable(var) or low in dynamic_cf:
            continue
        if low in switch_domains_cf or leaf_cf in switch_domains_cf:
            has_switch = True
        else:
            return False
    return has_switch


def _filter_user_conditions(
    cond_stack: list[str],
    dynamic_cf: set[str],
) -> tuple[str, ...]:
    """Keep only user-state conditions from ``cond_stack`` (dropping shader/pass guards)."""
    kept: list[str] = []
    for cond in cond_stack:
        low = cond.lower()
        # A test on a resource alias (``Alias !== null``) is the caller's own
        # binding state, resolved while tracing, never a switch a user sets.
        low = _ALIAS_NULL_TEST_RE.sub('', low).strip()
        if not low:
            continue
        if any(
            tok in low
            for tok in (
                'draw_type',
                'ps->cb_',
                'hammingdistance',
                '->format',
                'o0 ===',
                'o0 !==',
                'rt_width',
                'cutout_scope_active',
            )
        ):
            continue
        if re.search(r'\b(?:vs|ps)\s*[!=]=', low):
            continue
        vars_in = re.findall(r'\$[\\\w]+', cond)
        if vars_in and all(
            is_runtime_scope_variable(v) or v.casefold() in dynamic_cf
            for v in vars_in
        ):
            continue
        if not vars_in and re.search(r'\bx\d+\s*==', low):
            continue
        kept.append(cond)
    return tuple(kept)


def is_non_lod0_branch(stack: list[str]) -> bool:
    """Return True when ``stack`` can only execute at a reduced LOD (LOD1+).

    Handles ``$lod_level``, ``$lod_detected``, and ``$mesh_lod`` (including
    ``elif`` / ``else`` negations such as ``!($mesh_lod == 0)``).
    """
    lod_var_re = re.compile(r'\$(?:lod_level|lod_detected|mesh_lod)\b', re.IGNORECASE)
    lod_zero_re = re.compile(
        r'\$(?:lod_level|lod_detected|mesh_lod)\s*==\s*0\b', re.IGNORECASE
    )
    for cond in stack:
        text = cond.strip()
        if not lod_var_re.search(text):
            continue
        for conjunct in _split_top_and(text):
            c = _strip_parens(conjunct)
            if not lod_var_re.search(c):
                continue
            if c.startswith('!'):
                inner = _strip_parens(c[1:])
                if lod_zero_re.fullmatch(inner):
                    return True
                continue
            if lod_zero_re.fullmatch(c):
                continue
            return True
    return False


_PASS_GUARD_COND_RE = re.compile(
    r'rt_width|rt_height|o0\s*===|o0\s*!==|->format', re.IGNORECASE
)


def _strip_pass_guard_conditions(conds: list[str]) -> list[str]:
    """Drop render-target/format pass guards (``rt_width``, ``o0``, ``*->Format``).

    These are structural pass selectors already resolved by
    ``_is_shadow_only_guard`` pruning; keeping them only splits one logical
    draw into per-pass duplicates.  ``$var`` state conditions and shader
    terms (``vs ==``/``ps ==``/``$pass``/``$vNN``) stay untouched — the
    shader-variant collapser and non-colour-pass filter still need them.
    """
    return [c for c in conds if not _PASS_GUARD_COND_RE.search(str(c))]


# Mixed-transparency capture helpers bind their coverage mask onto a high
# scratch slot (``ps-t112`` for ZhuangFangyiMixed, ``ps-t118`` for
# ArdeliaMixed). A helper using another scratch slot must save that slot
# before replacing it. High slots alone also carry shader-private data.
_MIXED_MASK_RE = re.compile(
    r'^(ps-t(?!116\b)1\d\d)\s*=\s*((?:ref|res|reference)\s+)?([^\s;]+)', re.IGNORECASE
)
_SAVED_MASK_SLOT_RE = re.compile(
    r'^resource\w+\s*=\s*(?:ref|res|reference)\s+(ps-t1\d\d)$',
    re.IGNORECASE | re.MULTILINE,
)
_GREY_SCALE_RE = re.compile(
    r'^\$[\\\w]*grey_opacity_scale\s*=\s*(-?[\d.]+)\s*$', re.IGNORECASE
)


def _mixed_mask_alpha(defaults) -> float | None:
    """Resolve ``$grey_opacity_scale`` (possibly namespaced) from parsed defaults."""
    for key, value in (defaults or {}).items():
        leaf = str(key).rsplit('\\', 1)[-1].lstrip('$').casefold()
        if leaf == 'grey_opacity_scale' and isinstance(value, (int, float)):
            return float(value)
    return None


def _resolve_tracked_conditions(
    conds: list[str],
    variables: dict[str, int],
    defaults: dict | None = None,
    switch_vars_cf: set[str] | None = None,
    dynamic_cf: set[str] | None = None,
) -> tuple[list[str], bool]:
    """Fold conditions over tracked constants and non-switch defaults.

    Returns ``(kept_conditions, drop)`` where ``drop`` marks a branch that can
    never execute (e.g. ``if $part_id == 2`` while ``$part_id`` is pinned to
    ``3``, or ``!($enabled == 1)`` when ``$enabled`` is a non-switch constant
    default ``1``).  A condition is only folded when every ``$var`` it names
    is resolvable; user-controlled variables (key/panel/float switches and
    ``persist`` constants, all supplied via ``switch_vars_cf``) are never
    folded to defaults.
    """
    env: dict[str, int] = {}
    for key, value in (defaults or {}).items():
        if not isinstance(value, (int, float)):
            continue
        k = str(key)
        cf = k.casefold()
        is_dynamic = dynamic_cf and (
            cf in dynamic_cf
            or ('$' + k.lstrip('$')).casefold() in dynamic_cf
            or ('$' + k.rsplit('\\', 1)[-1].lstrip('$')).casefold() in dynamic_cf
        )
        if not is_dynamic and switch_vars_cf and (
            cf in switch_vars_cf
            or ('$' + k.lstrip('$')).casefold() in switch_vars_cf
            or ('$' + k.rsplit('\\', 1)[-1].lstrip('$')).casefold() in switch_vars_cf
        ):
            continue
        env[k if k.startswith('$') else '$' + k] = value
        if '\\' in k:
            env.setdefault('$' + k.rsplit('\\', 1)[-1], value)
    for key, value in variables.items():
        # Ephemeral runtime variables (dynamic) and user switches must never be
        # folded from the linear trace either: a one-shot transient write such
        # as ``$BShot = -1`` inside a first-frame sync branch freezes into the
        # trace and would otherwise kill every steady-state draw as a dead
        # branch.  The defaults loop above already skips them; apply the same
        # protection to tracked assignments.
        tk = str(key)
        tcf = tk.casefold()
        if (switch_vars_cf and (
            tcf in switch_vars_cf
            or ('$' + tk.lstrip('$')).casefold() in switch_vars_cf
            or ('$' + tk.rsplit('\\', 1)[-1].lstrip('$')).casefold() in switch_vars_cf
        )) or (dynamic_cf and (
            tcf in dynamic_cf
            or ('$' + tk.lstrip('$')).casefold() in dynamic_cf
            or ('$' + tk.rsplit('\\', 1)[-1].lstrip('$')).casefold() in dynamic_cf
        )):
            continue
        env['$' + tk.lstrip('$')] = value
        if '\\' in tk:
            env.setdefault('$' + tk.rsplit('\\', 1)[-1], value)
    if not env:
        return list(conds), False
    kept: list[str] = []
    for cond in conds:
        vars_in = re.findall(r'\$[\\\w]+', cond)
        if not vars_in or not all(v in env for v in vars_in):
            kept.append(cond)
            continue
        result = eval_condition_default(cond, env)
        if result is False:
            return kept, True
        if result is True:
            continue
        kept.append(cond)
    return kept, False


_PS_EQ_ATOM_RE = re.compile(
    r'^ps\s*==\s*(\$?[\\\w.]+)\s*$', re.IGNORECASE
)
_FILTER_INDEX_RE = re.compile(
    r'^filter_index\s*=\s*([^\s;]+)', re.IGNORECASE
)
_GLOBAL_SHADOW_RE = re.compile(
    r'^global\s+(?:persist\s+)?\$([\\\w]+)\s*=\s*([^\s;]+)', re.IGNORECASE
)
_VERTEX_BIND_RE = re.compile(
    rf'^(?:ib|vb[0-3])\s*=\s*{_REF_KW}(Resource[^\s,;]+)', re.IGNORECASE
)


def _normalize_ps_filter_token(token: str) -> str:
    return str(token or '').strip().casefold()


def _is_shadow_ps_filter(token: str, shadow_ps_tokens=None) -> bool:
    """Return True for a symbolic or inferred shadow pixel-shader filter."""
    norm = _normalize_ps_filter_token(token)
    if not norm:
        return False
    if shadow_ps_tokens and norm in shadow_ps_tokens:
        return True
    if norm.startswith('$'):
        leaf = norm.rsplit('\\', 1)[-1]
        if 'shadow' in leaf:
            return True
    return False


def _positive_ps_equalities(cond: str) -> set[str]:
    """Collect positive ``ps == <filter>`` atoms from one guard expression."""
    text = _strip_parens(str(cond or '').strip())
    if not text:
        return set()
    or_parts = _split_top_or(text)
    if len(or_parts) > 1:
        result: set[str] = set()
        for part in or_parts:
            result.update(_positive_ps_equalities(part))
        return result
    and_parts = _split_top_and(text)
    if len(and_parts) > 1:
        result = set()
        for part in and_parts:
            result.update(_positive_ps_equalities(part))
        return result
    if text.startswith('!'):
        return set()
    match = _PS_EQ_ATOM_RE.fullmatch(text)
    if match:
        return {_normalize_ps_filter_token(match.group(1))}
    return set()


def _resource_name_is_shadow(name: str, resources) -> bool:
    if not name:
        return False
    if 'shadow' in str(name).casefold():
        return True
    rd = (resources or {}).get(name)
    if rd is None:
        return False
    filename = (
        getattr(rd, 'normalized_filename', None)
        or getattr(rd, 'filename', '')
        or ''
    )
    return 'shadow' in str(filename).casefold()


def infer_shadow_ps_tokens(sections, resources=None) -> set[str]:
    """Infer pixel-shader filter tokens that select shadow-only passes.

    No numeric filter index is hardcoded.  Evidence comes from the mod itself:
    - ``[ShaderRegex*Shadow*]`` / ``[ShaderOverride*Shadow*]`` sections with a
      ``filter_index = ...`` declaration;
    - shadow-named global constants such as ``global $RabbitFXShadow = ...``;
    - vertex-buffer bindings of a ``*Shadow*`` resource inside a branch guarded
      by ``ps == <filter>`` (for example ``Resource...Position_Shadow`` bound
      under a ``ps == ... || rt_width == rt_height`` shadow branch).
    """
    tokens: set[str] = set()
    constants: dict[str, str] = {}

    for sec in sections or ():
        for raw in getattr(sec, 'lines', ()) or ():
            stripped = str(raw).partition(';')[0].strip()
            if not stripped:
                continue
            match = _GLOBAL_SHADOW_RE.match(stripped)
            if match:
                constants['$' + match.group(1).casefold()] = (
                    match.group(2).strip().casefold()
                )

    def add(token: str) -> None:
        norm = _normalize_ps_filter_token(token)
        if not norm:
            return
        tokens.add(norm)
        resolved = constants.get(norm)
        if resolved and re.fullmatch(r'-?\d+(?:\.\d+)?', resolved):
            tokens.add(resolved)

    for sec in sections or ():
        sec_name = str(getattr(sec, 'name', '') or '')
        if 'shadow' in sec_name.casefold():
            kv = getattr(sec, 'kv', {}) or {}
            filter_value = kv.get('filter_index')
            if filter_value:
                add(filter_value)
            for raw in getattr(sec, 'lines', ()) or ():
                stripped = str(raw).partition(';')[0].strip()
                match = _FILTER_INDEX_RE.match(stripped)
                if match:
                    add(match.group(1))
        for raw in getattr(sec, 'lines', ()) or ():
            stripped = str(raw).partition(';')[0].strip()
            if not stripped:
                continue
            match = _GLOBAL_SHADOW_RE.match(stripped)
            if match and 'shadow' in match.group(1).casefold():
                add(match.group(2))

    for sec in sections or ():
        tracker = BranchTracker()
        for raw in getattr(sec, 'lines', ()) or ():
            stripped = str(raw).partition(';')[0].strip()
            if not stripped:
                continue
            low = stripped.casefold()
            if low.startswith('if '):
                tracker.push_if(stripped[3:].strip())
                continue
            if low.startswith('elif '):
                tracker.next_elif(stripped[5:].strip())
                continue
            if low.startswith('else if '):
                tracker.next_elif(stripped[8:].strip())
                continue
            if low == 'else':
                tracker.next_else()
                continue
            if low.startswith('endif'):
                tracker.pop_endif()
                continue
            bind = _VERTEX_BIND_RE.match(stripped)
            if bind and _resource_name_is_shadow(bind.group(1), resources):
                for cond in tracker.conditions:
                    for token in _positive_ps_equalities(cond):
                        add(token)
    return tokens


def _is_shadow_only_guard(cond: str, shadow_ps_tokens=None) -> bool:
    """Return True when ``cond`` marks a shadow/depth-only render pass.

    Covers ``o0 === null`` (no colour target), ``rt_width == rt_height``
    (square render targets are shadow maps in EFMI dumper passes),
    ``*->Format == DXGI_FORMAT_D16_UNORM`` (depth-buffer passes such as
    white-shadow casts) and ``ps == <shadow filter>`` when the filter token is
    proven shadow-only by the mod's own shader/resource declarations
    (``shadow_ps_tokens`` or a shadow-named symbolic filter).  For conjunctions
    (``&&``) one shadow-only conjunct is enough; for disjunctions (``||``)
    every arm must be shadow-only.  Negated forms assert the colour pass and
    are ignored.
    """
    tokens = shadow_ps_tokens or ()

    def _check(text: str) -> bool:
        if not text:
            return False
        or_parts = _split_top_or(text)
        if len(or_parts) > 1:
            return all(_check(part) for part in or_parts)
        stripped = _strip_parens(text)
        if stripped != text and stripped:
            return _check(stripped)
        and_parts = _split_top_and(text)
        if len(and_parts) > 1:
            return any(_check(part) for part in and_parts)
        c = stripped
        negated = c.startswith('!')
        if negated:
            c = _strip_parens(c[1:].strip())
        low = c.lower()
        if 'o0 === null' in low:
            return not negated
        if negated:
            return False
        if re.fullmatch(r'rt_width\s*==\s*rt_height', low):
            return True
        ps_match = _PS_EQ_ATOM_RE.fullmatch(c)
        if ps_match and _is_shadow_ps_filter(ps_match.group(1), tokens):
            return True
        if re.fullmatch(r'[a-z0-9_.\[\]]+->format\s*==\s*dxgi_format_d16_unorm', low):
            return True
        return False

    return _check(str(cond or '').strip())


class TextureHelperTracer:
    """Tracer for non-draw texture setup helpers."""

    def __init__(
        self,
        section_map,
        draw_re,
        ttl_run_re,
        texture_bind_re,
        texture_kind_names,
        resources,
        defaults,
        infer_texture_kind,
        key_swaps=None,
        dynamic_variables=None,
    ):
        self.section_map = section_map
        self.draw_re = draw_re
        self.ttl_run_re = ttl_run_re
        self.texture_bind_re = texture_bind_re
        self.texture_kind_names = texture_kind_names
        self.resources = resources
        self.defaults = defaults
        self.infer_texture_kind = infer_texture_kind
        self.key_swaps = key_swaps or {}
        self.dynamic_variables = set(dynamic_variables or ())

    @staticmethod
    def _record_alias_arms(
        out_color_bindings: dict | list | None,
        alias_arms: dict[str, str] | None,
        cond_str: str,
        kind: str | None,
    ) -> None:
        """Add ``{caller switch condition: {kind: resource}}`` arms for one alias bind."""
        if not isinstance(out_color_bindings, dict) or not alias_arms or kind is None:
            return
        for c_expr, c_res in alias_arms.items():
            if cond_str:
                c_expr = f'{c_expr} && ({cond_str})'
            out_color_bindings.setdefault(ConditionExpr(c_expr), {})[kind] = c_res

    @staticmethod
    def extract_slot_format_hints(cond_stack: list[str]) -> dict[str, str]:
        return extract_slot_format_hints(cond_stack)

    def _trace_texture_helper(
        self,
        helper_name: str,
        out_textures: dict[str, str],
        out_color_bindings: dict[str, dict[str, str]] | list[dict],
        visited: set[str] | None = None,
        direct_colors: dict[str, dict[str, str]] | None = None,
        var_env: dict[str, int] | None = None,
        caller_aliases: dict[str, str] | None = None,
        caller_alias_bindings: dict[str, dict[str, str]] | None = None,
        out_slots: dict[str, tuple[str, str]] | None = None,
        caller_slot_kinds: dict[str, str] | None = None,
    ) -> None:
        """Trace ``helper_name``; ``caller_aliases`` / ``caller_alias_bindings`` are the
        resource aliases the calling command list holds, unconditional and per
        switch condition, used to resolve ``ps-tN = Alias`` binds;
        ``caller_slot_kinds`` maps the sampler slots the caller already bound to
        their texture kind.

        ``out_slots`` receives the final ``ps-tN`` binds as ``{slot: (kind,
        resource)}``; an empty resource means the helper rebinds the slot to
        nothing, which retires whatever the caller had bound there.
        """
        root_trace = direct_colors is None
        if direct_colors is None:
            direct_colors = {}
        if visited is None:
            visited = set()
        if helper_name in visited or len(visited) > 8:
            return
        low_name = helper_name.lower()
        if any(
            skip in low_name
            for skip in (
                'efmiv1\\',
                'rabbitfx\\',
                'efmittl\\',
                'restore',
                'texturesend',
                'cutoutend',
                'nativeend',
                'exit',
                'customshader_',
                'mergedskeleton',
                'clear',
            )
        ):
            return
        sec = resolve_section_name(self.section_map, helper_name)
        if sec is None or re.fullmatch(r'CommandList_Draw_Component\d+', sec.name):
            return
        if any(
            self.draw_re.search(raw.strip()) or self.ttl_run_re.match(raw.strip())
            for raw in sec.lines
        ):
            return
        visited.add(helper_name)
        branches = BranchTracker()
        aliases: dict[str, str] = {
            name.casefold(): target
            for name, target in (caller_aliases or {}).items()
            if target
        }
        # Caller arms arrive as ``{condition: {alias: resource}}``; the tracer
        # indexes them the other way round.
        alias_colors: dict[str, dict[str, str]] = {}
        for cond, arms in (caller_alias_bindings or {}).items():
            for name, res_name in arms.items():
                if res_name:
                    alias_colors.setdefault(name.casefold(), {})[cond] = res_name
        alias_re = re.compile(
            rf'^(Resource\w+)\s*=\s*{_REF_KW}(Resource[^\s;]+)', re.IGNORECASE
        )
        ps_assign_re = re.compile(
            rf'^(ps-t(?:\d+|\[[^\]]+\]))\s*=\s*{_REF_KW}(Resource[^\s;]+)',
            re.IGNORECASE,
        )
        dynamic_cf = {str(v).casefold() for v in self.dynamic_variables}

        # Object-system texture dispatch (Si Ink Mist CommandList019 style):
        # helpers branch on plain integer variables such as ``$v076`` that the
        # *caller* assigned immediately before ``run =``.  Those values are
        # deterministic runtime state for this invocation, so arms that cannot
        # execute must be skipped instead of first/last-seen merged.  Variables
        # absent from the tracked environment (user switches, object-detection
        # flags, shader probes) keep the verdict unknown and the arm is still
        # explored, preserving colour-variant harvesting.
        local_vars: dict[str, int] = dict(var_env or {})
        eval_frames: list[dict[str, bool]] = []

        def _verdict(cond: str) -> bool | None:
            # ``Alias !== null`` asks whether the caller left the alias bound.
            cond = _ALIAS_NULL_TEST_RE.sub(_alias_null_test, cond)
            env = {'$' + str(k).lstrip('$'): v for k, v in local_vars.items()}
            return _eval_sc(cond, env)

        def _alias_null_test(match: re.Match) -> str:
            value = aliases.get(match.group(1).casefold())
            if value is None:
                return match.group(0)
            bound = bool(value)
            return '1 == 1' if bound == (match.group(2) == '!==') else '1 == 0'

        def _frames_active() -> bool:
            return all(fr['active'] for fr in eval_frames)

        def user_condition_key(cond_stack: list[str]) -> str:
            user_conds = _filter_user_conditions(cond_stack, dynamic_cf)
            return ' && '.join(user_conds) if user_conds else ''

        for raw in sec.lines:
            st = raw.partition(';')[0].strip()
            if not st:
                continue
            low = st.lower()
            if low.startswith('if '):
                cond = st[3:].strip()
                branches.push_if(cond)
                verdict = _verdict(cond)
                eval_frames.append({
                    'closed': verdict is True,
                    'active': verdict is not False,
                })
                continue
            if low.startswith('elif ') or low.startswith('else if '):
                cond = st[5:].strip() if low.startswith('elif ') else st[8:].strip()
                branches.next_elif(cond)
                if eval_frames:
                    fr = eval_frames[-1]
                    if fr['closed']:
                        fr['active'] = False
                    else:
                        verdict = _verdict(cond)
                        fr['active'] = verdict is not False
                        if verdict is True:
                            fr['closed'] = True
                continue
            if low == 'else':
                branches.next_else()
                if eval_frames:
                    fr = eval_frames[-1]
                    fr['active'] = not fr['closed']
                continue
            if low.startswith('endif'):
                branches.pop_endif()
                if eval_frames:
                    eval_frames.pop()
                continue
            if not _frames_active():
                continue
            var_assign = _VAR_ASSIGN_RE.match(st)
            if var_assign:
                try:
                    local_vars[var_assign.group(1)] = int(var_assign.group(2))
                except (TypeError, ValueError):
                    pass
                continue
            h_conds = branches.conditions
            am = alias_re.match(st)
            if am:
                alias_name, target_res = am.group(1).casefold(), am.group(2)
                if (
                    not target_res.lower().startswith('ps-t')
                    and 'backup' not in alias_name
                    and 'saved' not in alias_name
                ):
                    vis = default_condition_visible(h_conds, self.defaults)
                    if vis or alias_name not in aliases:
                        aliases[alias_name] = target_res
                    cond_str = user_condition_key(h_conds)
                    if cond_str:
                        alias_colors.setdefault(alias_name, {})[cond_str] = target_res
                    else:
                        # An unconditional reassignment retires the caller's
                        # conditional arms of this alias.
                        alias_colors.pop(alias_name, None)
                continue
            rm = re.fullmatch(r'run\s*=\s*(\S+)', st, re.IGNORECASE)
            if rm:
                self._trace_texture_helper(
                    rm.group(1),
                    out_textures,
                    out_color_bindings,
                    visited,
                    direct_colors,
                    var_env=dict(local_vars),
                    caller_aliases=aliases,
                    caller_alias_bindings=alias_colors,
                )
                continue
            tx = self.texture_bind_re.search(st)
            if tx:
                kind = self.texture_kind_names.get(tx.group(1).lower(), tx.group(1))
                res_name = aliases.get(tx.group(2).casefold(), tx.group(2))
                if (
                    res_name in self.resources
                    and self.resources[res_name].normalized_filename
                ):
                    if default_condition_visible(h_conds, self.defaults) or kind not in out_textures:
                        out_textures[kind] = res_name
                    cond_str = user_condition_key(h_conds)
                    if cond_str:
                        direct_colors.setdefault(cond_str, {})[kind] = res_name
                continue
            pm = ps_assign_re.match(st)
            if pm:
                slot_name = pm.group(1).lower()
                raw_res = pm.group(2)
                raw_cf = raw_res.casefold()
                resolved, chain = raw_res, [raw_cf]
                while resolved.casefold() in aliases:
                    resolved = aliases[resolved.casefold()]
                    if resolved.casefold() in chain:
                        break
                    chain.append(resolved.casefold())
                # The alias chain back to the caller names the binding's role
                # (``ResourceCurrentN``); the static slot table only answers
                # when no link does.
                kind = next(
                    (
                        named for link in chain[:-1]
                        if (named := self.infer_texture_kind(link)) is not None
                    ),
                    None,
                )
                if kind is None:
                    kind = _infer_ps_slot_kind(
                        slot_name, resolved, h_conds, self.infer_texture_kind
                    )
                if kind is None:
                    kind = (caller_slot_kinds or {}).get(slot_name)
                # Last-write-wins unless an arm visible at defaults binds
                # the slot, exactly like ``out_textures`` below.
                records_slot = out_slots is not None and kind is not None and (
                    slot_name not in out_slots
                    or default_condition_visible(h_conds, self.defaults)
                )
                if (
                    resolved not in self.resources
                    or not self.resources[resolved].normalized_filename
                ):
                    if records_slot:
                        out_slots[slot_name] = (kind, '')
                    self._record_alias_arms(
                        out_color_bindings, alias_colors.get(raw_cf),
                        user_condition_key(h_conds) if kind is not None else '',
                        kind,
                    )
                    continue
                if records_slot:
                    out_slots[slot_name] = (kind, resolved)
                if kind in ('Diffuse', 'NormalMap', 'LightMap', 'HighLightMap', 'Emissive'):
                    if default_condition_visible(h_conds, self.defaults) or kind not in out_textures:
                        out_textures[kind] = resolved
                    cond_str = user_condition_key(h_conds)
                    if cond_str:
                        direct_colors.setdefault(cond_str, {})[kind] = resolved
                    # The caller's switch arms of this alias are texture arms
                    # of this slot whatever its current value is.
                    self._record_alias_arms(
                        out_color_bindings, alias_colors.get(raw_cf), cond_str, kind
                    )

        if root_trace and isinstance(out_color_bindings, dict):
            for c_expr, slot_map in direct_colors.items():
                for kind, res_name in slot_map.items():
                    # The unconditional/base texture already represents the default
                    # branch.  Emit only true variant arms; otherwise the exporter
                    # would clone an extra object whose material is identical to the
                    # default state.
                    if out_textures.get(kind) != res_name:
                        out_color_bindings.setdefault(
                            ConditionExpr(c_expr), {}
                        )[kind] = res_name


def _substitute_draw_vars(
    line: str,
    variables: dict[str, int],
    namespace: str | None = None,
) -> str:
    """Replace ``$name`` tokens inside a drawindexed line with tracked int assignments.

    Cross-namespace assignments (``$\\NS\\var = N``) are stored under their
    qualified key; an unqualified ``$var`` inside a section whose
    ``namespace`` is ``NS`` resolves to it, and a unique leaf suffix match is
    accepted as a last resort for helpers lacking a declared namespace.
    """

    def repl(m: re.Match) -> str:
        tok = m.group(1)
        if tok in variables:
            return str(variables[tok])
        if '\\' not in tok:
            if namespace:
                ns_key = '\\' + namespace + '\\' + tok
                if ns_key in variables:
                    return str(variables[ns_key])
            suffix = '\\' + tok
            matches = [k for k in variables if k.casefold().endswith(suffix.casefold())]
            if len(matches) == 1:
                return str(variables[matches[0]])
            return m.group(0)
        leaf = tok.rsplit('\\', 1)[-1]
        if leaf in variables:
            return str(variables[leaf])
        return m.group(0)

    return _VAR_TOKEN_RE.sub(repl, line)


def _extract_ttl_alpha_expr(raw_rhs: str) -> str | None:
    """Return cleaned expression when ``$\\EFMITTL\\alpha`` references a ``$var``."""
    cleaned = raw_rhs.partition(';')[0].strip()
    if '$' in cleaned:
        return cleaned
    return None


@dataclass
class _TexBranchFrame:
    """State saved on entering an ``if`` block inside a draw command list."""

    outer_conditions: list[str]
    saved_tex: dict[str, str]
    saved_ps_slots: dict[str, tuple[str, str]]
    # Resource aliases in force on block entry, and the net change the current
    # arm made to them (``''`` = cleared); merged exactly like texture arms.
    saved_aliases: dict[str, str] = field(default_factory=dict)
    current_alias_delta: dict[str, str] = field(default_factory=dict)
    had_draw: bool = False
    arms: list[tuple[str, dict[str, str]]] = field(default_factory=list)
    alias_arms: list[tuple[str, dict[str, str]]] = field(default_factory=list)
    material_passes: dict[str, dict[str, tuple[str, str]]] = field(default_factory=dict)
    current_delta: dict[str, str] = field(default_factory=dict)
    saw_else: bool = False
    saved_ttl: tuple[int | None, int | None, float | None, str | None, int | None] = (
        None,
        None,
        None,
        None,
        None,
    )
    default_ttl: tuple[int | None, int | None, float | None, str | None, int | None] | None = (
        None
    )
    saved_res: dict[str, str] = field(default_factory=dict)
    default_res: dict[str, str] | None = None
    ttl_arms: list[
        tuple[str, tuple[int | None, int | None, float | None, str | None, int | None]]
    ] = field(default_factory=list)

    def record_arm(self, condition, guard, slots):
        self.arms.append((condition, dict(self.current_delta)))
        self.alias_arms.append((condition, dict(self.current_alias_delta)))
        self.current_alias_delta = {}
        bindings = _format_bound_material_slots(guard, slots, self.current_delta)
        if bindings:
            self.material_passes[condition] = bindings

    def companion_slots(self, condition, delta):
        """Use one matching main material pass to complete a diffuse-only draw."""
        selected = self.material_passes.get(condition, {})
        if delta.keys() != {'Diffuse'} or selected.keys() != {'Diffuse'}:
            return {}
        companion_kinds = ('LightMap', 'NormalMap')
        candidates = {
            tuple(bindings[kind] for kind in companion_kinds)
            for bindings in self.material_passes.values()
            if bindings.keys() == {'Diffuse', *companion_kinds}
            and bindings['Diffuse'][1] == delta['Diffuse']
        }
        if len(candidates) != 1:
            return {}
        return dict(zip(companion_kinds, candidates.pop()))


def collect_component_draws(
    sections,
    draw_section_to_cids,
    components,
    mesh_comment_re,
    alpha_draw_comment_re,
    draw_re,
    texture_bind_re,
    ps_tex_bind_re,
    texture_kind_names,
    resources,
    defaults,
    infer_texture_kind,
    resolve_ttl_alpha,
    ttl_value_re,
    ttl_run_re,
    trace_texture_helper,
    var_dispatch_textures,
    var_dispatch_all,
    material_sites=None,
    *,
    key_swaps=None,
    section_map=None,
    dynamic_variables=None,
    dds_dims=None,
    protected_variables=None,
    shadow_ps_tokens=None,
):
    """Collect DrawRange records across active component draw command lists."""
    shadow_tokens = shadow_ps_tokens or ()

    def _shadow_only_guard(cond: str) -> bool:
        return _is_shadow_only_guard(cond, shadow_tokens)
    external_invocations: list[
        tuple[str, int, list[str], dict[str, str], dict[str, str], list[tuple[tuple[str, ...], str]]]
    ] = []
    has_explicit_entrypoints = bool(draw_section_to_cids)
    switch_domains_cf: dict[str, list[int]] = {}
    for k, v in (key_swaps or {}).items():
        vals = [int(x) for x in (v.get('values') or ()) if isinstance(x, (int, float))]
        if vals:
            switch_domains_cf[k.casefold()] = vals
            if '\\' in k:
                switch_domains_cf.setdefault(
                    ('$' + k.rsplit('\\', 1)[-1]).casefold(), vals
                )
    dynamic_cf = {str(v).casefold() for v in (dynamic_variables or ())}
    dynamic_set = set(dynamic_variables or ())
    protected_cf = set(switch_domains_cf) | dynamic_cf
    for _pv in (protected_variables or ()):
        _s = str(_pv)
        protected_cf.add(_s.casefold())
        protected_cf.add(('$' + _s.lstrip('$')).casefold())
        if '\\' in _s:
            protected_cf.add(
                ('$' + _s.rsplit('\\', 1)[-1].lstrip('$')).casefold()
            )

    seen_section_keys: set[tuple[str, str]] = set()
    backup_from_ps_re = re.compile(
        rf'^(Resource[^\s=;]+)\s*=\s*{_REF_KW}(ps-t\d+)\s*$', re.IGNORECASE
    )
    ps_any_assign_re = re.compile(
        rf'^(ps-t(?:\d+|\[[^\]]+\]))\s*=\s*{_REF_KW}([^\s;]+)\s*$',
        re.IGNORECASE,
    )
    rabbitfx_null_re = re.compile(
        rf'^Resource\\(?:EFMITTL|RabbitFX)\\([A-Za-z0-9_]+)\s*=\s*{_REF_KW}null\s*$',
        re.IGNORECASE,
    )
    cutout_alias_re = re.compile(
        rf'^(Resource\w*Cutout\w*Selected\w*)\s*=\s*{_REF_KW}([^\s;]+)\s*$',
        re.IGNORECASE,
    )

    def _resource_area(res_name: str) -> int:
        if dds_dims is None:
            return 0
        rd = resources.get(res_name)
        if rd is None or not rd.normalized_filename:
            return 0
        root_dir = getattr(sections[0], 'source_ini', None)
        if root_dir is None:
            return 0
        # Infer root via TextureKindInference bound root if available.
        bound_self = getattr(infer_texture_kind, '__self__', None)
        base = getattr(bound_self, 'root', root_dir.parent)
        w, h = dds_dims(base / rd.normalized_filename)
        return w * h

    resolve_pool_copy = make_pool_copy_resolver(sections, components)

    for section in sections:
        sec_key = (section.namespace.casefold(), section.name.casefold())
        cids_for_section: list[int] = []
        if section.name in draw_section_to_cids:
            cids_for_section = list(draw_section_to_cids[section.name])
        else:
            m = re.fullmatch(r'CommandList_Draw_Component(\d+)', section.name)
            if m and not has_explicit_entrypoints:
                cids_for_section = [int(m.group(1))]
        if not cids_for_section:
            continue
        if sec_key in seen_section_keys:
            # Skip duplicate same-name CommandList_Draw_ComponentN sections
            # (e.g. appended template residue in Mod 1 Component 16).
            continue
        seen_section_keys.add(sec_key)

        if any(PASS_THROUGH_DRAW_RE.match(raw.strip()) for raw in section.lines):
            for pass_cid in cids_for_section:
                components.setdefault(pass_cid, ComponentDef(pass_cid)).cpu_posed = True

        cid = cids_for_section[0]
        comp = components.setdefault(cid, ComponentDef(cid))

        branches = BranchTracker()
        tex_stack: list[_TexBranchFrame] = []
        pending_mesh_name = f'Component{cid}'
        pending_vertex_count: int | None = None
        pending_color_bindings: dict[str, dict[str, str]] = {}
        pending_ttl_first: int | None = None
        pending_ttl_count: int | None = None
        pending_ttl_alpha: float | None = None
        pending_ttl_alpha_expr: str | None = None
        pending_ttl_mask_channel: int | None = None
        pending_ttl_arms: list[
            tuple[list[str], int, int, float | None, str | None, int | None]
        ] = []
        pending_mask_res: str | None = None
        pending_mask_alpha: float | None = None
        current_resources: dict[str, str] = {}
        current_texture_refs: dict[str, str] = {}
        current_ps_slots: dict[str, tuple[str, str]] = {}
        # Resource aliases (``Diffuse = ref ResourceX``) the caller holds, and
        # the switch-conditional alias arms reachable from this command list.
        current_aliases: dict[str, str] = {}
        pending_alias_bindings: dict[str, dict[str, str]] = {}
        slot_backups: dict[str, tuple[str, str] | None] = {}
        cutout_selected_res: str | None = None
        active_cutouts: list[tuple[tuple[str, ...], str]] = []
        variables: dict[str, int] = {}
        variable_branches = VariableStateTracker(variables, branches, defaults)
        seen_draws: set[tuple] = set()

        def _recompute_from_ps_slots(
            removed_kind: str | None,
        ) -> None:
            if removed_kind is None:
                return
            replacement = None
            for _s, (k, r) in current_ps_slots.items():
                if k == removed_kind:
                    replacement = r
            if replacement is not None:
                current_texture_refs[removed_kind] = replacement
            else:
                current_texture_refs.pop(removed_kind, None)

        def _set_cutout(cond_tuple: tuple[str, ...], res_name: str) -> None:
            nonlocal active_cutouts
            rd = resources.get(res_name)
            if rd is None or not rd.normalized_filename:
                return
            norm_tuple = tuple(
                simplify_else_over_domain(c, switch_domains_cf)
                for c in cond_tuple
            )
            if not norm_tuple:
                active_cutouts = [((), res_name)]
                return
            active_cutouts = [
                (c, r) for c, r in active_cutouts if c != norm_tuple
            ]
            active_cutouts.append((norm_tuple, res_name))

        def _clear_cutouts(cond_tuple: tuple[str, ...]) -> None:
            nonlocal active_cutouts
            if not cond_tuple:
                active_cutouts = []

        def _record_tex_binding(
            kind: str,
            resource_name: str,
            from_ps_slot: str = '',
        ) -> None:
            if is_non_lod0_branch(branches.conditions):
                return
            # Shadow/depth-only passes (``rt_width == rt_height`` square-target
            # guard and friends) bind scratch textures purely for the shadow
            # cast — e.g. Chen Qianyu's ``ps-t[FilterTexture_C0_Diffuse]`` atlas
            # inside the Sun ShadowMap stage, after which ``RestoreInitialTextures``
            # returns the colour pass to native vanilla textures.  Letting those
            # bindings into the colour-material state machine poisons every mesh
            # drawn by the nested ``run`` with the shadow-pass texture.
            if any(_shadow_only_guard(c) for c in branches.conditions):
                return
            if _is_secondary_filter_slot(from_ps_slot, current_texture_refs, kind):
                return
            if (
                kind == 'Emissive'
                and from_ps_slot
                and 'Emissive' in current_texture_refs
                and not tex_stack
            ):
                old_area = _resource_area(current_texture_refs['Emissive'])
                new_area = _resource_area(resource_name)
                if old_area > new_area > 0:
                    return
            current_texture_refs[kind] = resource_name
            if from_ps_slot:
                current_ps_slots[from_ps_slot] = (kind, resource_name)
            if tex_stack:
                tex_stack[-1].current_delta[kind] = resource_name
            else:
                # Top-level unconditional texture assignment supersedes any
                # earlier conditional colour variant on the same texture kind.
                for cond_key in list(pending_color_bindings):
                    pending_color_bindings[cond_key].pop(kind, None)
                    if not pending_color_bindings[cond_key]:
                        del pending_color_bindings[cond_key]

        def _run_inline_state_helper(
            helper_sec: IniSection, depth: int = 0
        ) -> None:
            nonlocal cutout_selected_res, current_texture_refs
            if depth > 6:
                return
            h_branches = BranchTracker()
            for h_raw in helper_sec.lines:
                hst = h_raw.partition(';')[0].strip()
                if not hst:
                    continue
                hlow = hst.lower()
                if hlow.startswith('if '):
                    h_branches.push_if(hst[3:].strip())
                    continue
                if hlow.startswith('elif '):
                    h_branches.next_elif(hst[5:].strip())
                    continue
                if hlow.startswith('else if '):
                    h_branches.next_elif(hst[8:].strip())
                    continue
                if hlow == 'else':
                    h_branches.next_else()
                    continue
                if hlow.startswith('endif'):
                    h_branches.pop_endif()
                    continue
                full_conds = branches.conditions + h_branches.conditions
                user_conds = _filter_user_conditions(full_conds, dynamic_cf)

                bkp = backup_from_ps_re.match(hst)
                if bkp:
                    slot_backups[bkp.group(1).casefold()] = current_ps_slots.get(
                        bkp.group(2).lower()
                    )
                    continue

                ca = cutout_alias_re.match(hst)
                if ca:
                    rhs_tok = ca.group(2)
                    if rhs_tok.lower() == 'null':
                        cutout_selected_res = None
                        _clear_cutouts(user_conds)
                    elif rhs_tok in resources and resources[rhs_tok].normalized_filename:
                        cutout_selected_res = rhs_tok
                        _set_cutout(user_conds, rhs_tok)
                    continue

                sub_run = re.fullmatch(r'run\s*=\s*(\S+)', hst, re.IGNORECASE)
                if sub_run and section_map is not None:
                    sub_name = sub_run.group(1)
                    sub_low = sub_name.lower()
                    if any(
                        tok in sub_low
                        for tok in ('saferabbitfx', 'rabbitfx\\run', 'rabbitfx\\clean')
                    ):
                        continue
                    sub_sec = resolve_section_name(section_map, sub_name)
                    if sub_sec is not None and sub_sec is not helper_sec:
                        has_sub_d = any(
                            draw_re.search(x.strip()) or ttl_run_re.match(x.strip())
                            for x in sub_sec.lines
                        )
                        if not has_sub_d:
                            _run_inline_state_helper(sub_sec, depth + 1)
                            continue

                rnull = rabbitfx_null_re.match(hst)
                if rnull:
                    k = texture_kind_names.get(rnull.group(1).lower(), rnull.group(1))
                    current_texture_refs.pop(k, None)
                    continue

                tx = texture_bind_re.search(hst)
                if tx:
                    k = texture_kind_names.get(tx.group(1).lower(), tx.group(1))
                    rname = tx.group(2)
                    if k == 'FXMap' and _is_cutout_resource(rname):
                        _set_cutout(user_conds, rname)
                    elif (
                        not _is_backup_or_null_resource(rname)
                        and default_condition_visible(full_conds, defaults, dynamic_set)
                    ):
                        _record_tex_binding(k, rname)
                    continue

                pm = ps_any_assign_re.match(hst)
                if pm:
                    slot_tok = pm.group(1).lower()
                    rhs_tok = pm.group(2)
                    rhs_cf = rhs_tok.casefold()
                    if rhs_cf in current_aliases:
                        rhs_tok = current_aliases[rhs_cf] or 'null'
                        rhs_cf = rhs_tok.casefold()
                    if rhs_cf == 'null' or rhs_cf in slot_backups or (
                        rhs_tok not in resources
                        and ('backup' in rhs_cf or 'saved' in rhs_cf or 'save' in rhs_cf or 'slotentry' in rhs_cf)
                    ) or (
                        rhs_tok in resources
                        and not resources[rhs_tok].normalized_filename
                        and not rhs_cf.endswith('cutoutselected')
                        and rhs_cf != (cutout_selected_res or '').casefold()
                    ):
                        if slot_tok in _CUTOUT_SLOTS:
                            if rhs_cf != 'null':
                                _clear_cutouts(user_conds)
                            continue
                        restored = slot_backups.get(rhs_cf)
                        old = current_ps_slots.pop(slot_tok, None)
                        if restored is not None:
                            current_ps_slots[slot_tok] = restored
                            current_texture_refs[restored[0]] = restored[1]
                        elif old is not None:
                            _recompute_from_ps_slots(old[0])
                        continue
                    if slot_tok in _CUTOUT_SLOTS:
                        if rhs_cf.endswith('cutoutselected'):
                            if not active_cutouts and cutout_selected_res:
                                _set_cutout(user_conds, cutout_selected_res)
                            continue
                        if _is_cutout_resource(rhs_tok, slot_tok):
                            _set_cutout(user_conds, rhs_tok)
                        continue
                    if (
                        slot_tok.startswith('ps-t')
                        and slot_tok[4:].isdigit()
                        and int(slot_tok[4:]) >= 60
                    ):
                        # High ps-t70/71/72 mirror slots in ZfBunTexturesBegin:
                        # allow Diffuse/LightMap/NormalMap when named explicitly.
                        kind = infer_texture_kind(rhs_tok)
                    else:
                        kind = _infer_ps_slot_kind(
                            slot_tok, rhs_tok, full_conds, infer_texture_kind
                        )
                    if (
                        kind
                        and rhs_tok in resources
                        and resources[rhs_tok].normalized_filename
                        and default_condition_visible(full_conds, defaults, dynamic_set)
                    ):
                        _record_tex_binding(kind, rhs_tok, from_ps_slot=slot_tok)

        for line_index, raw in enumerate(section.lines):
            stripped = raw.strip()
            if not stripped:
                continue

            mm = mesh_comment_re.search(stripped)
            if mm:
                pending_mesh_name = mm.group(1)
                pending_vertex_count = int(mm.group(2))
                continue
            am = alpha_draw_comment_re.match(stripped)
            if am:
                pending_mesh_name = am.group(1).strip()
                pending_vertex_count = None
                continue

            is_ttl_comment = stripped.startswith(';') and 'EFMI TTL:' in stripped
            if stripped.startswith(';') and not is_ttl_comment:
                continue

            code = stripped.partition(';')[0].strip() if not is_ttl_comment else stripped
            if not code:
                continue
            low_code = code.lower()

            # Detect local shader-probe flags like `local $is_maxpot = 0` vs `$is_maxpot = 1`
            # inside HammingDistance / Format checks: keep the initial `0` default!
            var_assign = _VAR_ASSIGN_RE.match(code)
            if var_assign:
                variables[var_assign.group(1)] = int(var_assign.group(2))

            if low_code.startswith('if '):
                outer_conds = branches.conditions
                variable_branches.push_if()
                branches.push_if(code[3:].strip())
                tex_stack.append(
                    _TexBranchFrame(
                        outer_conditions=outer_conds,
                        saved_tex=dict(current_texture_refs),
                        saved_ps_slots=dict(current_ps_slots),
                        saved_aliases=dict(current_aliases),
                        saved_ttl=(
                            pending_ttl_first,
                            pending_ttl_count,
                            pending_ttl_alpha,
                            pending_ttl_alpha_expr,
                            pending_ttl_mask_channel,
                        ),
                        saved_res=dict(current_resources),
                    )
                )
                continue
            if low_code.startswith('elif ') or low_code.startswith('else if '):
                rhs_cond = code[5:].strip() if low_code.startswith('elif ') else code[8:].strip()
                if tex_stack and branches:
                    cur_cond = branches.conditions[-1]
                    tex_stack[-1].record_arm(cur_cond, branches.frames[-1][1], current_ps_slots)
                    if (
                        not _shadow_only_guard(cur_cond)
                        and not is_non_lod0_branch(branches.conditions)
                    ):
                        if (
                            pending_ttl_first is not None
                            and pending_ttl_count is not None
                            and (pending_ttl_first, pending_ttl_count)
                            != (tex_stack[-1].saved_ttl[0], tex_stack[-1].saved_ttl[1])
                        ):
                            tex_stack[-1].ttl_arms.append((
                                cur_cond,
                                (
                                    pending_ttl_first,
                                    pending_ttl_count,
                                    pending_ttl_alpha,
                                    pending_ttl_alpha_expr,
                                    pending_ttl_mask_channel,
                                ),
                            ))
                        if default_condition_visible(branches.conditions, defaults, dynamic_set):
                            tex_stack[-1].default_ttl = (
                                pending_ttl_first,
                                pending_ttl_count,
                                pending_ttl_alpha,
                                pending_ttl_alpha_expr,
                                pending_ttl_mask_channel,
                            )
                            tex_stack[-1].default_res = dict(current_resources)
                    current_texture_refs = dict(tex_stack[-1].saved_tex)
                    current_ps_slots = dict(tex_stack[-1].saved_ps_slots)
                    current_resources = dict(tex_stack[-1].saved_res)
                    current_aliases = dict(tex_stack[-1].saved_aliases)
                    tex_stack[-1].current_delta = {}
                    tex_stack[-1].current_alias_delta = {}
                    (
                        pending_ttl_first,
                        pending_ttl_count,
                        pending_ttl_alpha,
                        pending_ttl_alpha_expr,
                        pending_ttl_mask_channel,
                    ) = tex_stack[-1].saved_ttl
                variable_branches.switch_arm()
                branches.next_elif(rhs_cond)
                continue
            if low_code == 'else':
                if tex_stack and branches:
                    cur_cond = branches.conditions[-1]
                    tex_stack[-1].record_arm(cur_cond, branches.frames[-1][1], current_ps_slots)
                    if (
                        not _shadow_only_guard(cur_cond)
                        and not is_non_lod0_branch(branches.conditions)
                    ):
                        if (
                            pending_ttl_first is not None
                            and pending_ttl_count is not None
                            and (pending_ttl_first, pending_ttl_count)
                            != (tex_stack[-1].saved_ttl[0], tex_stack[-1].saved_ttl[1])
                        ):
                            tex_stack[-1].ttl_arms.append((
                                cur_cond,
                                (
                                    pending_ttl_first,
                                    pending_ttl_count,
                                    pending_ttl_alpha,
                                    pending_ttl_alpha_expr,
                                    pending_ttl_mask_channel,
                                ),
                            ))
                        if default_condition_visible(branches.conditions, defaults, dynamic_set):
                            tex_stack[-1].default_ttl = (
                                pending_ttl_first,
                                pending_ttl_count,
                                pending_ttl_alpha,
                                pending_ttl_alpha_expr,
                                pending_ttl_mask_channel,
                            )
                            tex_stack[-1].default_res = dict(current_resources)
                    current_texture_refs = dict(tex_stack[-1].saved_tex)
                    current_ps_slots = dict(tex_stack[-1].saved_ps_slots)
                    current_resources = dict(tex_stack[-1].saved_res)
                    current_aliases = dict(tex_stack[-1].saved_aliases)
                    tex_stack[-1].current_delta = {}
                    tex_stack[-1].current_alias_delta = {}
                    tex_stack[-1].saw_else = True
                    (
                        pending_ttl_first,
                        pending_ttl_count,
                        pending_ttl_alpha,
                        pending_ttl_alpha_expr,
                        pending_ttl_mask_channel,
                    ) = tex_stack[-1].saved_ttl
                variable_branches.switch_arm()
                branches.next_else()
                continue
            if low_code.startswith('endif'):
                variable_branches.pop_endif()
                guard = branches.frames[-1][1] if branches else ''
                last_cond = branches.pop_endif()
                if tex_stack:
                    frame = tex_stack.pop()
                    if last_cond:
                        frame.record_arm(last_cond, guard, current_ps_slots)
                        full_last = [*frame.outer_conditions, last_cond]
                        if (
                            not _shadow_only_guard(last_cond)
                            and not is_non_lod0_branch(full_last)
                        ):
                            if (
                                pending_ttl_first is not None
                                and pending_ttl_count is not None
                                and (pending_ttl_first, pending_ttl_count)
                                != (frame.saved_ttl[0], frame.saved_ttl[1])
                            ):
                                frame.ttl_arms.append((
                                    last_cond,
                                    (
                                        pending_ttl_first,
                                        pending_ttl_count,
                                        pending_ttl_alpha,
                                        pending_ttl_alpha_expr,
                                        pending_ttl_mask_channel,
                                    ),
                                ))
                            if default_condition_visible(
                                full_last,
                                defaults,
                                dynamic_set,
                            ):
                                if frame.default_ttl is None:
                                    frame.default_ttl = (
                                        pending_ttl_first,
                                        pending_ttl_count,
                                        pending_ttl_alpha,
                                        pending_ttl_alpha_expr,
                                        pending_ttl_mask_channel,
                                    )
                                if frame.default_res is None:
                                    frame.default_res = dict(current_resources)
                    if not frame.had_draw and frame.ttl_arms:
                        distinct_ttl = {
                            (t[0], t[1])
                            for _, t in frame.ttl_arms
                            if t[0] is not None and t[1] is not None
                        }
                        if len(distinct_ttl) >= 2 and all(
                            _is_user_switch_branch(c, switch_domains_cf, dynamic_cf)
                            for c, _ in frame.ttl_arms
                            if c
                        ):
                            pending_ttl_arms = [
                                (
                                    [*frame.outer_conditions, arm_cond],
                                    t[0],
                                    t[1],
                                    t[2],
                                    t[3],
                                    t[4],
                                )
                                for arm_cond, t in frame.ttl_arms
                                if t[0] is not None and t[1] is not None
                            ]
                    if frame.default_ttl is not None and not frame.had_draw:
                        (
                            pending_ttl_first,
                            pending_ttl_count,
                            pending_ttl_alpha,
                            pending_ttl_alpha_expr,
                            pending_ttl_mask_channel,
                        ) = frame.default_ttl
                    if frame.had_draw:
                        # Draws occurred inside the conditional block: restore
                        # pre-block texture/resource state unless saved_res was empty.
                        current_texture_refs = dict(frame.saved_tex)
                        current_ps_slots = dict(frame.saved_ps_slots)
                        current_aliases = dict(frame.saved_aliases)
                        if frame.saved_res:
                            current_resources = dict(frame.saved_res)
                        elif frame.default_res is not None:
                            current_resources = dict(frame.default_res)
                    else:
                        if frame.default_res is not None:
                            current_resources = dict(frame.default_res)
                        else:
                            current_resources = dict(frame.saved_res)
                        # Draw-free block: apply ONLY the arm true at defaults, and
                        # capture structural texture variants across switch arms.
                        merged = dict(frame.saved_tex)
                        non_empty_arms = [
                            (c, d) for c, d in frame.arms if d
                        ]
                        applied_default = False
                        current_ps_slots = dict(frame.saved_ps_slots)
                        merged_aliases = dict(frame.saved_aliases)
                        for arm_cond, delta in frame.alias_arms:
                            if default_condition_visible(
                                [*frame.outer_conditions, *([arm_cond] if arm_cond else [])],
                                defaults,
                                dynamic_set,
                            ):
                                for ak, av in delta.items():
                                    if av:
                                        merged_aliases[ak] = av
                                    else:
                                        merged_aliases.pop(ak, None)
                                break
                        current_aliases = merged_aliases
                        for arm_cond, delta in frame.arms:
                            full_arm = [*frame.outer_conditions, arm_cond]
                            if is_non_lod0_branch(full_arm):
                                continue
                            if default_condition_visible(
                                full_arm, defaults, dynamic_set
                            ):
                                for dk, dv in delta.items():
                                    if dv:
                                        merged[dk] = dv
                                    else:
                                        merged.pop(dk, None)
                                for kind, (slot, resource) in frame.companion_slots(arm_cond, delta).items():
                                    if kind not in merged:
                                        merged[kind] = resource
                                        current_ps_slots[slot] = (kind, resource)
                                applied_default = True
                                break
                        current_texture_refs = merged if applied_default else dict(frame.saved_tex)

                        for cond, arm in _switch_arm_bindings(
                            frame.arms,
                            frame.saved_tex,
                            frame.outer_conditions,
                            frame.saw_else,
                            switch_domains_cf,
                            dynamic_cf,
                        ).items():
                            pending_color_bindings.setdefault(
                                ConditionExpr(cond), {}
                            ).update(arm)
                        for cond, arm in _switch_arm_bindings(
                            frame.alias_arms,
                            frame.saved_aliases,
                            frame.outer_conditions,
                            frame.saw_else,
                            switch_domains_cf,
                            dynamic_cf,
                        ).items():
                            pending_alias_bindings.setdefault(cond, {}).update(
                                arm
                            )
                continue

            condition_stack = branches.conditions

            bkp = backup_from_ps_re.match(code)
            if bkp:
                slot_backups[bkp.group(1).casefold()] = current_ps_slots.get(
                    bkp.group(2).lower()
                )
                continue

            alias_assign = _RESOURCE_ALIAS_ASSIGN_RE.match(code)
            if alias_assign and not cutout_alias_re.match(code):
                alias_name = alias_assign.group(1).casefold()
                target = alias_assign.group(2)
                resolved = current_aliases.get(target, target)
                if resolved.lower() == 'null' or (
                    resolved not in resources
                    or not resources[resolved].normalized_filename
                ):
                    new_value = ''
                else:
                    new_value = resolved
                current_aliases[alias_name] = new_value
                if tex_stack:
                    tex_stack[-1].current_alias_delta[alias_name] = new_value
                else:
                    # A top-level assignment supersedes earlier conditional arms.
                    for arm in pending_alias_bindings.values():
                        arm.pop(alias_name, None)
                continue
            ca = cutout_alias_re.match(code)
            if ca:
                user_conds = _filter_user_conditions(condition_stack, dynamic_cf)
                rhs_tok = ca.group(2)
                if rhs_tok.lower() == 'null':
                    cutout_selected_res = None
                    _clear_cutouts(user_conds)
                elif rhs_tok in resources and resources[rhs_tok].normalized_filename:
                    cutout_selected_res = rhs_tok
                    _set_cutout(user_conds, rhs_tok)
                continue

            bind = re.match(
                rf'^(ib|vb0|vb1|vb2|vb3)\s*=\s*{_REF_KW}(?:(Resource[^\s,;]+)|(Pool\w+)\s*\[[^\]]*\])',
                code,
                re.IGNORECASE,
            )
            if bind:
                key = bind.group(1).lower()
                resource_name = bind.group(2)
                if resource_name is None:
                    # `vb0 = ref Pool008[$v021]` — the RWBuffer pool element is
                    # a GPU-side shape-key/deformer scratch copy; fall back to
                    # the CPU-side resource it was initialised from.
                    resource_name = resolve_pool_copy(bind.group(3), cid)
            if bind and resource_name:
                if not is_non_lod0_branch(condition_stack):
                    current_resources[key] = resource_name
                    if (
                        not condition_stack
                        or default_condition_visible(
                            condition_stack, defaults, dynamic_set
                        )
                    ) and key not in comp.resources:
                        comp.resources[key] = resource_name
                elif key not in current_resources and key not in comp.resources:
                    comp.resources[key] = resource_name
                    current_resources[key] = resource_name

            if PASS_THROUGH_DRAW_RE.match(code):
                comp.cpu_posed = True
                pass_stack = tuple(condition_stack)
                if (
                    pass_stack not in comp.pass_through_conditions
                    and not any(
                        _shadow_only_guard(c) for c in condition_stack
                    )
                ):
                    comp.pass_through_conditions.append(pass_stack)
                    if not pass_stack:
                        # Vanilla geometry redrawn with no condition: the
                        # textures in force are this component's material.
                        for kind, res_name in current_texture_refs.items():
                            comp.texture_refs.setdefault(kind, res_name)
                for cond, arm in pending_color_bindings.items():
                    comp.color_bindings.setdefault(str(cond), {}).update(arm)

            disp_assign = re.fullmatch(
                r'(\$\w*draw\w*)\s*=\s*(\d+)', code, re.IGNORECASE
            )
            if disp_assign:
                dvar, dval = disp_assign.group(1), int(disp_assign.group(2))
                if dval != 0:
                    matched_tex = dict(var_dispatch_all.get(dvar, {}))
                    matched_tex.update(
                        var_dispatch_textures.get((dvar, dval), {})
                    )
                    for mk, mv in matched_tex.items():
                        _record_tex_binding(mk, mv)
                continue

            if re.fullmatch(
                r'run\s*=\s*CommandList\\RabbitFX\\Clean(?:Textures)?',
                code,
                re.IGNORECASE,
            ):
                if not any(_shadow_only_guard(c) for c in condition_stack):
                    active_cutouts = []
                continue

            if re.fullmatch(
                r'run\s*=\s*CommandList_RestoreNativeTextures',
                code,
                re.IGNORECASE,
            ) or re.fullmatch(
                r'run\s*=\s*RestoreInitialTextures',
                code,
                re.IGNORECASE,
            ):
                current_texture_refs = {}
                current_ps_slots = {}
                active_cutouts = []
                continue

            rnull = rabbitfx_null_re.match(code)
            if rnull:
                kind = texture_kind_names.get(
                    rnull.group(1).lower(), rnull.group(1)
                )
                current_texture_refs.pop(kind, None)
                if tex_stack:
                    tex_stack[-1].current_delta[kind] = ''
                continue

            tex = texture_bind_re.search(code)
            if tex:
                kind = texture_kind_names.get(tex.group(1).lower(), tex.group(1))
                resource_name = tex.group(2)
                if kind == 'FXMap' and _is_cutout_resource(resource_name):
                    user_conds = _filter_user_conditions(condition_stack, dynamic_cf)
                    _set_cutout(user_conds, resource_name)
                elif not _is_backup_or_null_resource(resource_name):
                    _record_tex_binding(kind, resource_name)
                continue

            pm = ps_any_assign_re.match(code)
            if pm:
                slot_tok = pm.group(1).lower()
                rhs_tok = pm.group(2)
                rhs_cf = rhs_tok.casefold()
                user_conds = _filter_user_conditions(condition_stack, dynamic_cf)
                if rhs_cf == 'null' or rhs_cf in slot_backups or (
                    rhs_tok not in resources
                    and ('backup' in rhs_cf or 'saved' in rhs_cf or 'save' in rhs_cf or 'slotentry' in rhs_cf)
                ) or (
                    rhs_tok in resources
                    and not resources[rhs_tok].normalized_filename
                    and not rhs_cf.endswith('cutoutselected')
                    and rhs_cf != (cutout_selected_res or '').casefold()
                ):
                    if slot_tok in _CUTOUT_SLOTS:
                        if rhs_cf != 'null':
                            _clear_cutouts(user_conds)
                    else:
                        restored = slot_backups.get(rhs_cf)
                        old = current_ps_slots.pop(slot_tok, None)
                        if restored is not None:
                            current_ps_slots[slot_tok] = restored
                            current_texture_refs[restored[0]] = restored[1]
                        elif old is not None:
                            _recompute_from_ps_slots(old[0])
                elif slot_tok in _CUTOUT_SLOTS:
                    if rhs_cf.endswith('cutoutselected'):
                        if not active_cutouts and cutout_selected_res:
                            _set_cutout(user_conds, cutout_selected_res)
                    elif _is_cutout_resource(rhs_tok, slot_tok):
                        _set_cutout(user_conds, rhs_tok)
                elif not (
                    slot_tok.startswith('ps-t')
                    and slot_tok[4:].isdigit()
                    and int(slot_tok[4:]) >= 60
                ):
                    kind = _infer_ps_slot_kind(
                        slot_tok, rhs_tok, condition_stack, infer_texture_kind
                    )
                    if (
                        kind
                        and rhs_tok in resources
                        and resources[rhs_tok].normalized_filename
                    ):
                        _record_tex_binding(kind, rhs_tok, from_ps_slot=slot_tok)
                continue

            ttl_value = ttl_value_re.match(code)
            if ttl_value:
                if not tex_stack:
                    pending_ttl_arms = []
                if ttl_value.group(1).lower() == 'first':
                    pending_ttl_first = int(ttl_value.group(2))
                else:
                    pending_ttl_count = int(ttl_value.group(2))
                continue

            if low_code.startswith(r'$\efmittl\alpha') and '=' in code:
                rhs_alpha = code.split('=', 1)[1]
                pending_ttl_alpha = resolve_ttl_alpha(rhs_alpha)
                pending_ttl_alpha_expr = _extract_ttl_alpha_expr(rhs_alpha)
                continue
            if low_code.startswith(r'$\efmittl\mask_channel') and '=' in code:
                try:
                    pending_ttl_mask_channel = int(code.split('=', 1)[1].strip())
                except ValueError:
                    pass
                continue

            is_ttl_draw = is_ttl_comment
            if ttl_run_re.match(code):
                if pending_ttl_arms:
                    arms_to_emit = list(pending_ttl_arms)
                    pending_ttl_arms = []
                    pending_ttl_count = None
                    pending_ttl_first = None
                    pending_ttl_alpha = None
                    pending_ttl_alpha_expr = None
                    pending_ttl_mask_channel = None
                    for tf in tex_stack:
                        tf.had_draw = True
                    if is_non_lod0_branch(condition_stack) or any(
                        _shadow_only_guard(c) for c in condition_stack
                    ):
                        continue
                    draw_resources = dict(current_resources)
                    draw_textures = dict(current_texture_refs)
                    draw_cutouts = list(active_cutouts)
                    draw_colors = {
                        ConditionExpr(k): dict(v)
                        for k, v in pending_color_bindings.items()
                    }
                    selection = (
                        material_sites.get((id(section), line_index))
                        if material_sites
                        else None
                    )
                    for (
                        arm_conds,
                        arm_first,
                        arm_count,
                        arm_alpha,
                        arm_alpha_expr,
                        arm_mask_ch,
                    ) in arms_to_emit:
                        if arm_count <= 3:
                            comp.degenerate_draw_count += 1
                            continue
                        arm_conditions, arm_dead = _resolve_tracked_conditions(
                            list(arm_conds),
                            variables,
                            defaults,
                            protected_cf,
                            dynamic_cf,
                        )
                        if arm_dead:
                            continue
                        arm_conditions = _strip_pass_guard_conditions(arm_conditions)
                        arm_key = (
                            arm_count,
                            arm_first,
                            tuple(arm_conditions),
                            True,
                            arm_alpha,
                            arm_alpha_expr,
                            arm_mask_ch,
                            tuple(sorted(draw_resources.items())),
                            tuple(sorted(draw_textures.items())),
                            tuple(draw_cutouts),
                        )
                        if arm_key in seen_draws:
                            continue
                        seen_draws.add(arm_key)
                        arm_draw = DrawRange(
                            component_id=cid,
                            count=arm_count,
                            first=arm_first,
                            conditions=arm_conditions,
                            mesh_name=pending_mesh_name,
                            commented_vertex_count=pending_vertex_count,
                            ttl=True,
                            ttl_alpha=arm_alpha,
                            ttl_alpha_expr=arm_alpha_expr,
                            ttl_mask_channel=arm_mask_ch,
                            color_bindings=draw_colors,
                            cutout_refs=draw_cutouts,
                            resources=draw_resources,
                            texture_refs=draw_textures,
                        )
                        comp.draws.extend(
                            selection.draws(arm_draw) if selection else [arm_draw]
                        )
                    continue
                if pending_ttl_first is None or pending_ttl_count is None:
                    continue
                count, first = pending_ttl_count, pending_ttl_first
                ttl_alpha = pending_ttl_alpha
                ttl_alpha_expr = pending_ttl_alpha_expr
                ttl_mask_channel = pending_ttl_mask_channel
                pending_ttl_count = None
                pending_ttl_first = None
                pending_ttl_alpha = None
                pending_ttl_alpha_expr = None
                pending_ttl_mask_channel = None
                is_ttl_draw = True
            else:
                ttl_alpha = None
                ttl_alpha_expr = None
                ttl_mask_channel = None
                run = re.fullmatch(r'run\s*=\s*(\S+)', code, re.IGNORECASE)
                if run:
                    helper_name = run.group(1)
                    target_sec = (
                        resolve_section_name(section_map, helper_name)
                        if section_map is not None
                        else None
                    )
                    if target_sec is not None:
                        # Track mixed-transparency mask helpers
                        # (``ps-t112 = ResourceMask`` bind / ``= ref`` restore)
                        # such as CommandList\ZhuangFangyiMixed\Bind|Restore.
                        helper_lines = [
                            line.partition(';')[0].strip() for line in target_sec.lines
                        ]
                        saved_slots = {
                            slot.casefold()
                            for slot in _SAVED_MASK_SLOT_RE.findall('\n'.join(helper_lines))
                        }
                        for line in helper_lines:
                            _mm = _MIXED_MASK_RE.match(line)
                            if _mm:
                                slot, ref, _rhs = _mm.groups()
                                _rd = resources.get(_rhs)
                                _rhs_cf = _rhs.casefold()
                                _is_ref = bool(ref)
                                if _is_ref and not any(
                                    k in _rhs_cf for k in ('saved', 'save', 'backup')
                                ):
                                    # Capture-pipeline internal reference such as
                                    # ``ps-t117 = ref ResourcePart05Depth`` (depth
                                    # peel feed): neither a mask bind nor a restore,
                                    # leave the pending mask untouched.
                                    pass
                                elif (
                                    _is_ref
                                    or _rhs_cf == 'null'
                                    or _rd is None
                                    or not _rd.normalized_filename
                                ):
                                    pending_mask_res = None
                                    pending_mask_alpha = None
                                elif slot.casefold() in saved_slots or slot.casefold() == 'ps-t112':
                                    pending_mask_res = _rhs
                            _ma = _GREY_SCALE_RE.match(line)
                            if _ma:
                                try:
                                    pending_mask_alpha = float(_ma.group(1))
                                except ValueError:
                                    pass
                    has_ext_draws = target_sec is not None and any(
                        draw_re.search(r.strip())
                        or 'drawindexed' in r.lower()
                        or ttl_run_re.match(r.strip())
                        or (
                            re.match(r'^\s*run\s*=\s*(\S+)', r, re.IGNORECASE)
                            and not any(
                                k in r.lower()
                                for k in (
                                    'texturesbegin',
                                    'texturesend',
                                    'cutoutbegin',
                                    'cutoutend',
                                    'cutoutapply',
                                    'nativebegin',
                                    'nativeend',
                                    'bindfxmap',
                                    'fxmap',
                                    'saferabbitfx',
                                    'clearrabbitfx',
                                    'rabbitfx\\run',
                                    'rabbitfx\\clean',
                                )
                            )
                        )
                        for r in target_sec.lines
                    )
                    helper_low = helper_name.lower()
                    if (
                        target_sec is not None
                        and not has_ext_draws
                        and (
                            any(
                                tok in helper_low
                                for tok in (
                                    'texturesbegin',
                                    'texturesend',
                                    'cutoutbegin',
                                    'cutoutend',
                                    'cutoutapply',
                                    'nativebegin',
                                    'nativeend',
                                    'restore',
                                    'bindfxmap',
                                    'fxmap',
                                    'clearrabbitfx',
                                )
                            )
                            or (
                                'rabbitfx' in helper_low
                                and 'rabbitfx\\run' not in helper_low
                                and 'rabbitfx\\clean' not in helper_low
                            )
                        )
                    ):
                        if any(_shadow_only_guard(c) for c in condition_stack):
                            continue
                        if 'bindfxmap' in helper_low and not _filter_user_conditions(
                            condition_stack, dynamic_cf
                        ):
                            active_cutouts = []
                        _run_inline_state_helper(target_sec)
                        continue
                    helper_tex: dict[str, str] = {}
                    helper_colors: dict[str, dict[str, str]] = {}
                    helper_slots: dict[str, tuple[str, str]] = {}
                    trace_texture_helper(
                        helper_name,
                        helper_tex,
                        helper_colors,
                        var_env=dict(variables),
                        caller_aliases=current_aliases,
                        caller_alias_bindings={
                            str(k): dict(v)
                            for k, v in pending_alias_bindings.items()
                        },
                        out_slots=helper_slots,
                        caller_slot_kinds={
                            slot: kind for slot, (kind, _res) in current_ps_slots.items()
                        },
                    )
                    # A helper rebinding a sampler slot replaces whatever the
                    # caller held there, including binding it to nothing.
                    for slot, (kind, res_name) in helper_slots.items():
                        old = current_ps_slots.pop(slot, None)
                        if old is not None and old[0] != kind:
                            _recompute_from_ps_slots(old[0])
                        if res_name:
                            _record_tex_binding(kind, res_name, from_ps_slot=slot)
                        else:
                            _recompute_from_ps_slots(kind)
                    if helper_tex:
                        for hk, hv in helper_tex.items():
                            if not any(kind == hk for kind, _ in helper_slots.values()):
                                _record_tex_binding(hk, hv)
                    if helper_colors:
                        for ck, cv in helper_colors.items():
                            pending_color_bindings.setdefault(
                                ConditionExpr(ck), {}
                            ).update(cv)
                    if has_ext_draws and any(
                        _shadow_only_guard(c) for c in condition_stack
                    ):
                        continue
                    if has_ext_draws:
                        for tf in tex_stack:
                            tf.had_draw = True
                    external_invocations.append((
                        helper_name,
                        cid,
                        list(condition_stack),
                        dict(current_resources),
                        dict(current_texture_refs),
                        list(active_cutouts),
                        dict(variables),
                        {
                            ConditionExpr(k): dict(v)
                            for k, v in pending_color_bindings.items()
                        },
                        pending_ttl_first,
                        pending_ttl_count,
                        pending_ttl_alpha,
                        pending_ttl_alpha_expr,
                        pending_ttl_mask_channel,
                        (
                            pending_mask_res,
                            pending_mask_alpha
                            if pending_mask_alpha is not None
                            else _mixed_mask_alpha(defaults),
                        )
                        if pending_mask_res
                        else None,
                    ))
                    continue
                dm = draw_re.search(
                    _substitute_draw_vars(code, variables, section.namespace)
                )
                if not dm:
                    continue
                count = int(dm.group(1) or dm.group(3))
                first = int(dm.group(2) or dm.group(4))

            for tf in tex_stack:
                tf.had_draw = True
            if is_non_lod0_branch(condition_stack):
                continue
            if any(_shadow_only_guard(c) for c in condition_stack):
                continue
            if count <= 3:
                comp.degenerate_draw_count += 1
                continue
            conditions, _dead_branch = _resolve_tracked_conditions(
                list(condition_stack),
                variables,
                defaults,
                protected_cf,
                dynamic_cf,
            )
            if _dead_branch:
                continue
            conditions = _strip_pass_guard_conditions(conditions)
            draw_resources = dict(current_resources)
            draw_textures = dict(current_texture_refs)
            draw_cutouts = list(active_cutouts)
            draw_colors = {
                ConditionExpr(k): dict(v)
                for k, v in pending_color_bindings.items()
            }
            key = (
                count,
                first,
                tuple(conditions),
                is_ttl_draw,
                ttl_alpha,
                ttl_alpha_expr,
                ttl_mask_channel,
                tuple(sorted(draw_resources.items())),
                tuple(sorted(draw_textures.items())),
                tuple(draw_cutouts),
            )
            if key in seen_draws:
                continue
            seen_draws.add(key)
            draw = DrawRange(
                component_id=cid,
                count=count,
                first=first,
                conditions=conditions,
                mesh_name=pending_mesh_name,
                commented_vertex_count=pending_vertex_count,
                ttl=is_ttl_draw,
                ttl_alpha=ttl_alpha,
                ttl_alpha_expr=ttl_alpha_expr,
                ttl_mask_channel=ttl_mask_channel,
                color_bindings=draw_colors,
                cutout_refs=draw_cutouts,
                resources=draw_resources,
                texture_refs=draw_textures,
            )
            selection = (
                material_sites.get((id(section), line_index))
                if material_sites
                else None
            )
            comp.draws.extend(selection.draws(draw) if selection else [draw])

        if not comp.draws and not comp.cpu_posed and not comp.texture_only_passthrough:
            # Component has an entry point that skips native drawing and emits
            # no custom draws (e.g. hidden cloth/mask replacement).
            comp.ib_skip_only = True

    return external_invocations


def replay_external_draws(
    external_invocations,
    section_map,
    draw_re,
    ttl_run_re,
    ttl_value_re,
    mesh_comment_re,
    texture_bind_re,
    ps_tex_bind_re,
    texture_kind_names,
    resources,
    components,
    infer_texture_kind,
    resolve_ttl_alpha,
    material_sites=None,
    *,
    defaults=None,
    key_swaps=None,
    dynamic_variables=None,
    protected_variables=None,
    trace_texture_helper=None,
    shadow_ps_tokens=None,
) -> None:
    """Replay external ``run = CommandList* / CustomShader*`` draw helpers."""
    shadow_tokens = shadow_ps_tokens or ()

    def _shadow_only_guard(cond: str) -> bool:
        return _is_shadow_only_guard(cond, shadow_tokens)
    external_draw_seen: set[tuple] = set()
    defaults_map = dict(defaults or {})
    dynamic_set = set(dynamic_variables or ())
    dynamic_cf = {str(v).casefold() for v in dynamic_set}
    replay_switch_cf: set[str] = set()
    for _sw_name in (key_swaps or {}):
        replay_switch_cf.add(str(_sw_name).casefold())
        replay_switch_cf.add(
            ('$' + str(_sw_name).lstrip('$')).casefold()
        )
        if '\\' in str(_sw_name):
            replay_switch_cf.add(
                ('$' + str(_sw_name).rsplit('\\', 1)[-1].lstrip('$')).casefold()
            )
    for _pv in (protected_variables or ()):
        _s = str(_pv)
        replay_switch_cf.add(_s.casefold())
        replay_switch_cf.add(('$' + _s.lstrip('$')).casefold())
        if '\\' in _s:
            replay_switch_cf.add(
                ('$' + _s.rsplit('\\', 1)[-1].lstrip('$')).casefold()
            )
    for _dv in dynamic_set:
        _s = str(_dv)
        replay_switch_cf.add(_s.casefold())
        replay_switch_cf.add(('$' + _s.lstrip('$')).casefold())
        if '\\' in _s:
            replay_switch_cf.add(
                ('$' + _s.rsplit('\\', 1)[-1].lstrip('$')).casefold()
            )
    deduped_sections = list({id(s): s for s in section_map.values()}.values())
    resolve_pool_copy = make_pool_copy_resolver(deduped_sections, components)

    def _section_direct_draws(sec) -> bool:
        return any(
            draw_re.search(raw.strip())
            or 'drawindexed' in raw.lower()
            or ttl_run_re.match(raw.strip())
            for raw in getattr(sec, 'lines', ())
        )

    def _section_has_draw_subtree(
        section_name: str,
        seen: set[tuple[str, str]] | None = None,
        depth: int = 0,
    ) -> bool:
        if depth >= 8:
            return False
        sec = resolve_section_name(section_map, section_name)
        if sec is None:
            return False
        if seen is None:
            seen = set()
        key = (str(getattr(sec, 'namespace', '') or '').casefold(), sec.name.casefold())
        if key in seen:
            return False
        seen.add(key)
        if _section_direct_draws(sec):
            return True
        for raw in getattr(sec, 'lines', ()):
            st = raw.partition(';')[0].strip()
            rm = re.fullmatch(r'run\s*=\s*(\S+)', st, re.IGNORECASE)
            if rm and _section_has_draw_subtree(rm.group(1), seen, depth + 1):
                return True
        return False

    def append_external_draws(
        section_name: str,
        prefix_conditions: list[str],
        caller_component: int,
        inherited_resources: dict[str, str],
        inherited_textures: dict[str, str],
        depth: int = 0,
        inherited_variables: dict[str, int] | None = None,
        inherited_runtime_slots: dict[str, str] | None = None,
        inherited_cutouts: list[tuple[tuple[str, ...], str]] | None = None,
        inherited_colors: dict[str, dict[str, str]] | None = None,
        inherited_ttl: tuple[
            int | None, int | None, float | None, str | None, int | None
        ] = (None, None, None, None, None),
        inherited_mask: tuple[str, float | None] | None = None,
    ) -> None:
        if depth >= 8:
            return
        target = resolve_section_name(section_map, section_name)
        if target is None or re.fullmatch(
            r'CommandList_Draw_Component\d+', target.name
        ):
            return
        has_draw = any(
            draw_re.search(raw.strip())
            or 'drawindexed' in raw.lower()
            or re.match(r'\s*run\s*=', raw, re.IGNORECASE)
            or ttl_run_re.match(raw.strip())
            for raw in target.lines
        )
        if not has_draw:
            return

        is_additive_overlay_shader = target.name.lower().startswith(
            'customshader'
        ) and any(
            re.match(
                r'^\s*blend(?:\[\d+\])?\s*=\s*add\s+\S+\s+one\b', r, re.I
            )
            for r in target.lines
        )

        target_component = caller_component
        target_comp = components.setdefault(
            target_component, ComponentDef(target_component)
        )
        target_resources = dict(inherited_resources)
        target_texture_refs = dict(inherited_textures)
        target_color_bindings = {
            ConditionExpr(k): dict(v)
            for k, v in (inherited_colors or {}).items()
        }
        runtime_slots = dict(inherited_runtime_slots or {})
        slot_branches = []
        for key, value in target_resources.items():
            target_comp.resources.setdefault(key, value)

        pending_name = target.name
        pending_vertex_count: int | None = None
        local_branches = BranchTracker()
        (
            pending_ttl_first,
            pending_ttl_count,
            pending_ttl_alpha,
            pending_ttl_alpha_expr,
            pending_ttl_mask_channel,
        ) = inherited_ttl
        local_variables: dict[str, int] = dict(inherited_variables or {})
        local_variable_branches = VariableStateTracker(
            local_variables, local_branches, defaults_map
        )
        ps_any_re = re.compile(
            rf'^(ps-t(?:\d+|\[[^\]]+\]))\s*=\s*{_REF_KW}(Resource[^\s;]+)',
            re.IGNORECASE,
        )

        for line_index, raw in enumerate(target.lines):
            stripped = raw.strip()
            if not stripped:
                continue
            statement = stripped.partition(';')[0].strip().lower()
            if statement.startswith('if '):
                slot_branches.append((dict(runtime_slots), [], False))
            elif slot_branches and (
                statement == 'else'
                or statement.startswith(('elif ', 'else if '))
            ):
                before, exits, _ = slot_branches[-1]
                exits.append(runtime_slots)
                runtime_slots = dict(before)
                slot_branches[-1] = before, exits, statement == 'else'
            elif slot_branches and statement == 'endif':
                before, exits, has_else = slot_branches.pop()
                if not has_else:
                    exits.append(before)
                runtime_slots = {
                    k: v
                    for k, v in runtime_slots.items()
                    if all(path.get(k) == v for path in exits)
                }

            slot_write = re.match(r'^(ps-t\d+)\s*=', statement)
            if slot_write:
                slot = slot_write[1]
                runtime_slots.pop(slot, None)
                assignment = ps_any_re.match(stripped.partition(';')[0].strip())
                if assignment and int(slot[4:]) < 60:
                    resource = resources.get(assignment.group(2))
                    if (
                        resource
                        and not resource.filename
                        and (resource.type or '').casefold() == 'texture2d'
                    ):
                        runtime_slots[slot] = assignment.group(2)

            mm = mesh_comment_re.search(stripped)
            if mm:
                pending_name = mm.group(1)
                pending_vertex_count = int(mm.group(2))
                continue

            is_ttl_comment = stripped.startswith(';') and 'EFMI TTL:' in stripped
            if stripped.startswith(';') and not is_ttl_comment:
                continue
            code = stripped.partition(';')[0].strip() if not is_ttl_comment else stripped
            if not code:
                continue
            low_code = code.lower()

            var_assign = _VAR_ASSIGN_RE.match(code)
            if var_assign:
                local_variables[var_assign.group(1)] = int(var_assign.group(2))

            if low_code.startswith('if '):
                local_variable_branches.push_if()
                local_branches.push_if(code[3:].strip())
                continue
            if low_code.startswith('elif '):
                local_variable_branches.switch_arm()
                local_branches.next_elif(code[5:].strip())
                continue
            if low_code.startswith('else if '):
                local_variable_branches.switch_arm()
                local_branches.next_elif(code[8:].strip())
                continue
            if low_code == 'else':
                local_variable_branches.switch_arm()
                local_branches.next_else()
                continue
            if low_code.startswith('endif'):
                local_variable_branches.pop_endif()
                local_branches.pop_endif()
                continue

            local_conditions = local_branches.conditions

            bind = re.match(
                rf'^(ib|vb0|vb1|vb2|vb3)\s*=\s*{_REF_KW}(?:(Resource[^\s,;]+)|(Pool\w+)\s*\[[^\]]*\])',
                code,
                re.IGNORECASE,
            )
            if bind:
                key = bind.group(1).lower()
                resource_name = bind.group(2)
                if resource_name is None:
                    resource_name = resolve_pool_copy(
                        bind.group(3), target_component
                    )
            if bind and resource_name:
                if not is_non_lod0_branch(prefix_conditions + local_conditions):
                    target_comp.resources.setdefault(key, resource_name)
                    target_resources[key] = resource_name
                continue

            tex = texture_bind_re.search(code)
            if tex:
                kind = texture_kind_names.get(tex.group(1).lower(), tex.group(1))
                if not _is_backup_or_null_resource(tex.group(2)):
                    target_texture_refs[kind] = tex.group(2)
                continue

            ps_tex = ps_any_re.match(code)
            if ps_tex:
                slot_tok = ps_tex.group(1).lower()
                res_name = ps_tex.group(2)
                is_high_slot = (
                    slot_tok.startswith('ps-t')
                    and slot_tok[4:].isdigit()
                    and int(slot_tok[4:]) >= 60
                )
                if not is_high_slot or is_additive_overlay_shader or 'emissive' in res_name.lower():
                    kind = _infer_ps_slot_kind(
                        slot_tok,
                        res_name,
                        local_conditions,
                        infer_texture_kind,
                    )
                    if is_additive_overlay_shader and kind in (
                        None,
                        'Diffuse',
                        'Emissive',
                    ):
                        kind = 'Emissive'
                    if (
                        kind
                        and res_name in resources
                        and resources[res_name].normalized_filename
                    ):
                        target_texture_refs[kind] = res_name
                continue

            nested_run = re.fullmatch(r'run\s*=\s*(\S+)', code, re.IGNORECASE)
            if nested_run and not ttl_run_re.match(code):
                nested_name = nested_run.group(1)
                if (
                    resolve_section_name(section_map, nested_name) is not None
                    and not any(
                        _shadow_only_guard(c)
                        for c in prefix_conditions + local_conditions
                    )
                ):
                    if (
                        trace_texture_helper is not None
                        and not _section_has_draw_subtree(nested_name)
                    ):
                        # Texture-routing helper inside a draw callback (e.g.
                        # Midnight Serenade's CommandList_SetTextures_ComponentN):
                        # apply its base textures and conditional switch arms to
                        # subsequent draws instead of discarding them with the
                        # drawless recursion.
                        helper_tex: dict[str, str] = {}
                        helper_colors: dict[str, dict[str, str]] = {}
                        trace_texture_helper(
                            nested_name,
                            helper_tex,
                            helper_colors,
                            var_env=dict(local_variables),
                        )
                        if helper_tex:
                            target_texture_refs.update(helper_tex)
                        if helper_colors:
                            for cond_expr, arm in helper_colors.items():
                                target_color_bindings.setdefault(
                                    ConditionExpr(str(cond_expr)), {}
                                ).update(arm)
                    else:
                        append_external_draws(
                            nested_name,
                            prefix_conditions + local_conditions,
                            target_component,
                            dict(target_resources),
                            dict(target_texture_refs),
                            depth + 1,
                            local_variables,
                            runtime_slots,
                            inherited_cutouts,
                            target_color_bindings,
                            (
                                pending_ttl_first,
                                pending_ttl_count,
                                pending_ttl_alpha,
                                pending_ttl_alpha_expr,
                                pending_ttl_mask_channel,
                            ),
                            inherited_mask,
                        )
                continue

            ttl_value = ttl_value_re.match(code)
            if ttl_value:
                if ttl_value.group(1).lower() == 'first':
                    pending_ttl_first = int(ttl_value.group(2))
                else:
                    pending_ttl_count = int(ttl_value.group(2))
                continue

            if low_code.startswith(r'$\efmittl\alpha') and '=' in code:
                rhs_alpha = code.split('=', 1)[1]
                pending_ttl_alpha = resolve_ttl_alpha(rhs_alpha)
                pending_ttl_alpha_expr = _extract_ttl_alpha_expr(rhs_alpha)
                continue
            if low_code.startswith(r'$\efmittl\mask_channel') and '=' in code:
                try:
                    pending_ttl_mask_channel = int(code.split('=', 1)[1].strip())
                except ValueError:
                    pass
                continue

            is_ttl_draw = is_ttl_comment
            if ttl_run_re.match(code):
                if pending_ttl_first is None or pending_ttl_count is None:
                    continue
                count, first = pending_ttl_count, pending_ttl_first
                ttl_alpha = pending_ttl_alpha
                ttl_alpha_expr = pending_ttl_alpha_expr
                ttl_mask_channel = pending_ttl_mask_channel
                pending_ttl_count = None
                pending_ttl_first = None
                pending_ttl_alpha = None
                pending_ttl_alpha_expr = None
                pending_ttl_mask_channel = None
                is_ttl_draw = True
            else:
                dm = draw_re.search(
                    _substitute_draw_vars(
                        code, local_variables, getattr(target, 'namespace', None)
                    )
                )
                if not dm:
                    continue
                count = int(dm.group(1) or dm.group(3))
                first = int(dm.group(2) or dm.group(4))
                ttl_alpha = None
                ttl_alpha_expr = None
                ttl_mask_channel = None

            conditions = prefix_conditions + local_conditions
            if is_non_lod0_branch(conditions):
                continue
            if any(_shadow_only_guard(c) for c in conditions):
                continue
            conditions, _dead_branch = _resolve_tracked_conditions(
                conditions, local_variables, defaults_map, replay_switch_cf,
                dynamic_cf,
            )
            if _dead_branch:
                continue
            conditions = _strip_pass_guard_conditions(conditions)
            if count <= 3:
                target_comp.degenerate_draw_count += 1
                continue

            if is_additive_overlay_shader:
                # Fold additive CustomShader overlays onto the matching base
                # draw (if they supply an Emissive texture) or drop them when
                # procedural (e.g. `blend = ADD SRC_ALPHA ONE` + custom HLSL PS)
                # instead of duplicating opaque actor/weapon geometry!
                matched_base = [
                    d
                    for d in target_comp.draws
                    if d.first == first
                    and d.count == count
                    and d.resources.get('ib') == target_resources.get('ib')
                ]
                if matched_base:
                    emissive_res = target_texture_refs.get('Emissive')
                    if emissive_res and emissive_res != inherited_textures.get(
                        'Emissive'
                    ):
                        local_var_cf = {
                            f'${k.casefold()}' for k in local_variables
                        }
                        eval_env = {
                            **defaults_map,
                            **{f'${k}': v for k, v in local_variables.items()},
                        }
                        effective_dyn = {
                            d
                            for d in dynamic_set
                            if d.casefold() not in local_var_cf
                        }
                        is_default_overlay = default_condition_visible(
                            conditions, eval_env, effective_dyn
                        )
                        if is_default_overlay:
                            for base_d in matched_base:
                                base_d.texture_refs.setdefault(
                                    'Emissive', emissive_res
                                )
                    continue

            draw_resources = dict(target_resources)
            draw_textures = dict(target_texture_refs)
            if inherited_mask and not is_ttl_draw:
                # Mixed-transparency helper bound ``ps-t112 = <mask>`` before
                # submitting this draw (e.g. ``CommandList\ZhuangFangyiMixed\
                # Bind/Draw/Restore``): at runtime the pixel shader writes
                # ``alpha = mask.x * $grey_opacity_scale`` and discards only
                # mask==0 texels, which maps onto the TTL alpha-bake path.
                draw_textures.setdefault('Mask', inherited_mask[0])
                is_ttl_draw = True
                ttl_alpha = inherited_mask[1]
                ttl_mask_channel = 0
            draw_cutouts = list(inherited_cutouts or ())
            draw_colors = {
                ConditionExpr(k): dict(v)
                for k, v in target_color_bindings.items()
            }
            key = (
                target_component,
                count,
                first,
                tuple(conditions),
                is_ttl_draw,
                ttl_alpha,
                ttl_alpha_expr,
                ttl_mask_channel,
                tuple(sorted(draw_resources.items())),
                tuple(sorted(draw_textures.items())),
                tuple(sorted(runtime_slots.items())),
                tuple(draw_cutouts),
            )
            if key in external_draw_seen:
                continue
            external_draw_seen.add(key)
            draw = DrawRange(
                component_id=target_component,
                count=count,
                first=first,
                conditions=conditions,
                mesh_name=pending_name,
                commented_vertex_count=pending_vertex_count,
                ttl=is_ttl_draw,
                ttl_alpha=ttl_alpha,
                ttl_alpha_expr=ttl_alpha_expr,
                ttl_mask_channel=ttl_mask_channel,
                color_bindings=draw_colors,
                cutout_refs=draw_cutouts,
                resources=draw_resources,
                texture_refs=draw_textures,
                runtime_texture_slots=dict(runtime_slots),
            )
            selection = (
                material_sites.get((id(target), line_index))
                if material_sites
                else None
            )
            target_comp.draws.extend(selection.draws(draw) if selection else [draw])

        if target_comp.draws:
            target_comp.ib_skip_only = False

    for item in external_invocations:
        (
            section_name,
            cid,
            conditions,
            inherited_resources,
            inherited_textures,
            *rest,
        ) = item
        inherited_cutouts = rest[0] if len(rest) > 0 else []
        inherited_vars = rest[1] if len(rest) > 1 else None
        inherited_colors = rest[2] if len(rest) > 2 else None
        inherited_ttl = (
            tuple(rest[3:8])
            if len(rest) >= 8
            else (None, None, None, None, None)
        )
        inherited_mask = rest[8] if len(rest) > 8 else None
        append_external_draws(
            section_name,
            conditions,
            cid,
            inherited_resources,
            inherited_textures,
            0,
            inherited_vars,
            None,
            inherited_cutouts,
            inherited_colors,
            inherited_ttl,
            inherited_mask,
        )


def harvest_variable_dispatch_textures(
    sections: list[IniSection],
    resources: dict,
    defaults: dict[str, int | float],
    infer_texture_kind,
) -> tuple[dict, dict]:
    """Harvest variable-dispatched ``[TextureOverride_Texture*]`` sections."""
    var_dispatch_textures: dict[tuple[str, int], dict[str, str]] = {}
    var_dispatch_all: dict[str, dict[str, str]] = {}
    _this_re_early = re.compile(
        rf'^this\s*=\s*{_REF_KW}(Resource[^\s;]+)', re.IGNORECASE
    )
    for sec in sections:
        if not sec.name.lower().startswith('textureoverride_texture'):
            continue
        branches = BranchTracker()
        for raw in sec.lines:
            st = raw.partition(';')[0].strip()
            if not st:
                continue
            low = st.lower()
            if low.startswith('if '):
                branches.push_if(st[3:].strip())
                continue
            if low.startswith('elif '):
                branches.next_elif(st[5:].strip())
                continue
            if low.startswith('else if '):
                branches.next_elif(st[8:].strip())
                continue
            if low == 'else':
                branches.next_else()
                continue
            if low.startswith('endif'):
                branches.pop_endif()
                continue
            tm = _this_re_early.match(st)
            if not tm:
                continue
            res_name = tm.group(1)
            res_obj = resources.get(res_name)
            if not res_obj or not res_obj.normalized_filename:
                continue
            kind = infer_texture_kind(res_name)
            if kind not in ('Diffuse', 'NormalMap', 'LightMap', 'HighLightMap', 'Emissive'):
                continue
            dispatch_targets: list[tuple[str, int]] = []
            dispatch_bare_vars: list[str] = []
            other_conds: list[str] = []
            for cond in branches.conditions:
                eq_matches = re.findall(
                    r'(\$\w*draw\w*)\s*==\s*(\d+)', cond, re.IGNORECASE
                )
                if eq_matches:
                    for vname, vval in eq_matches:
                        dispatch_targets.append((vname, int(vval)))
                    continue
                bare_m = re.findall(r'(\$\w*draw\w*)\b', cond, re.IGNORECASE)
                if bare_m and '==' not in cond and '!=' not in cond:
                    for vname in bare_m:
                        dispatch_bare_vars.append(vname)
                    continue
                other_conds.append(cond)
            if not dispatch_targets and not dispatch_bare_vars:
                continue
            nested_ok = True
            for oc in other_conds:
                val = eval_condition_default(oc, defaults)
                if val is False:
                    nested_ok = False
                    break
            if not nested_ok:
                continue
            if dispatch_targets:
                for key_disp in dispatch_targets:
                    var_dispatch_textures.setdefault(key_disp, {}).setdefault(
                        kind, res_name
                    )
            elif dispatch_bare_vars:
                for vname in dispatch_bare_vars:
                    var_dispatch_all.setdefault(vname, {}).setdefault(
                        kind, res_name
                    )
    return var_dispatch_textures, var_dispatch_all


_SHADER_EQ_TOKEN_RE = re.compile(
    r'\b(?:ps|vs)(?:\s*==\s*\S+|->cb_size\(\d+\)\s*==\s*\d+)',
    re.IGNORECASE,
)


def _classify_shader_term(term: str) -> tuple[bool, str] | None:
    """Return ``(is_positive, normalized_predicate)`` for a shader guard, or ``None``."""
    s = str(term or '').strip()
    if not s:
        return None
    if s.startswith('!'):
        inner = _strip_parens(s[1:])
        if _SHADER_EQ_TOKEN_RE.search(inner):
            return False, inner
        return None
    inner = _strip_parens(s)
    if _SHADER_EQ_TOKEN_RE.search(inner):
        return True, inner
    return None


def _shader_terms(
    conditions: list[str],
) -> tuple[dict[str, str], dict[str, str], tuple[str, ...]]:
    """Split draw conditions into positive shader map, negated shader map, and the rest."""
    pos_shader: dict[str, str] = {}
    neg_shader: dict[str, str] = {}
    rest: list[str] = []
    for condition in conditions or ():
        condition_text = str(condition).strip()
        split_parts = _split_top_and(condition_text)
        if len(split_parts) > 1 and all(
            _classify_shader_term(part) is not None for part in split_parts
        ):
            terms_to_classify = split_parts
        else:
            terms_to_classify = [condition_text]
        for text in terms_to_classify:
            classified = _classify_shader_term(text)
            if classified is None:
                rest.append(text)
            elif classified[0]:
                pos_shader.setdefault(classified[1], text)
            else:
                neg_shader.setdefault(classified[1], text)
    return pos_shader, neg_shader, tuple(sorted(rest))


def _remove_condition_term(condition: str, term: str) -> str:
    """Remove one atomic term from a possibly compounded ``&&`` condition."""
    wanted = str(term).strip()
    if not wanted:
        return str(condition).strip()
    parts = _split_top_and(str(condition).strip())
    if len(parts) <= 1:
        return '' if str(condition).strip() == wanted else str(condition).strip()
    kept = [part for part in parts if part.strip() != wanted]
    return ' && '.join(kept)


_RUNTIME_IMPLEMENTATION_LEAF_VARS = frozenset({
    'merged_skeleton_instance_id',
    'draw_call_instance_id',
    'instance_config_vs_cb_slot',
    'double_sided',
})


def _is_runtime_implementation_atom(atom: str) -> bool:
    """Whether one condition atom only selects a renderer implementation path."""
    text = _strip_parens(str(atom or '').strip())
    if text.startswith('!'):
        text = _strip_parens(text[1:].strip())
    if not text:
        return False
    if _classify_shader_term(text) is not None:
        return True
    low = text.casefold()
    if 'vs-cb' in low or 'ps-cb' in low:
        return True
    variables = re.findall(r'\$[\\\w]+', text)
    if not variables:
        return False
    for var in variables:
        leaf = var.rsplit('\\', 1)[-1].lstrip('$').casefold()
        if leaf in _RUNTIME_IMPLEMENTATION_LEAF_VARS:
            continue
        if leaf.startswith(('alpha_ready_', 'alpha_pending_')):
            continue
        return False
    return True


def _strip_runtime_implementation_conditions(conditions: list[str]) -> tuple[str, ...]:
    """Remove renderer implementation guards while preserving user-facing state."""
    stripped: list[str] = []
    for condition in conditions or ():
        parts = _split_top_and(str(condition).strip())
        if len(parts) > 1:
            kept = [
                part.strip()
                for part in parts
                if part.strip() and not _is_runtime_implementation_atom(part)
            ]
            if kept:
                text = ' && '.join(kept)
            elif any(_is_runtime_implementation_atom(part) for part in parts):
                continue
            else:
                text = str(condition).strip()
        elif _is_runtime_implementation_atom(str(condition)):
            continue
        else:
            text = str(condition).strip()
        if text and text not in stripped:
            stripped.append(text)
    return tuple(stripped)


def drop_shader_variant_draws(components: dict) -> int:
    """Drop custom-shader draws when their plain fallback draws the same range."""
    dropped = 0

    def _is_negated_pass_chain(cond: str, pass_vars: set[str]) -> bool:
        parts = [part.strip() for part in str(cond).split('&&')]
        if not parts:
            return False
        matched_vars = set()
        for part in parts:
            m = re.fullmatch(r'!\((\$v\d+)\s*==\s*\d+\)', part, re.IGNORECASE)
            if not m:
                return False
            matched_vars.add(m.group(1))
        return bool(matched_vars) and matched_vars.issubset(pass_vars)

    pass_index_re = re.compile(r'^(\$v\d+)\s*==\s*\d+$', re.IGNORECASE)
    object_guard_re = re.compile(
        r'^\$v\d+\s*&&\s*\(?x\d+\s*==\s*\d+', re.IGNORECASE
    )
    for component in components.values():
        # EFMI object-system shaders may fan one visual draw out into P1..Pn
        # implementation passes, with a plain fallback in the final else arm.
        # Those passes are alternate render implementations of the same
        # geometry, not independent visual states.  Keep the fallback and
        # collapse the pass selector before the generic shader-variant pass.
        pre_groups: dict[tuple[int, int, bool, str], list] = {}
        for draw in component.draws:
            ib_name = str((getattr(draw, 'resources', None) or {}).get('ib', ''))
            pre_groups.setdefault(
                (int(draw.first), int(draw.count), bool(draw.ttl), ib_name), []
            ).append(draw)
        pre_drop_ids: set[int] = set()
        for draws in pre_groups.values():
            pass_draws = []
            pass_vars: set[str] = set()
            for draw in draws:
                if not re.fullmatch(
                    r'CustomShaderP\d+', str(getattr(draw, 'mesh_name', '')), re.IGNORECASE
                ):
                    continue
                vars_for_draw = {
                    m.group(1)
                    for cond in (draw.conditions or ())
                    if (m := pass_index_re.fullmatch(str(cond).strip()))
                }
                if vars_for_draw:
                    pass_draws.append(draw)
                    pass_vars.update(vars_for_draw)
            fallbacks = [draw for draw in draws if id(draw) not in {
                id(pass_draw) for pass_draw in pass_draws
            }]
            if not pass_draws or not fallbacks:
                continue
            pre_drop_ids.update(id(draw) for draw in pass_draws)
            for fallback in fallbacks:
                fallback.conditions = [
                    cond
                    for cond in (fallback.conditions or ())
                    if not _is_negated_pass_chain(cond, pass_vars)
                ]
            for positive in list(fallbacks):
                if id(positive) in pre_drop_ids:
                    continue
                for guard in list(positive.conditions or ()):
                    guard_text = str(guard).strip()
                    if not object_guard_re.match(guard_text):
                        continue
                    negated_guard = '!(' + guard_text + ')'
                    positive_rest = [
                        str(c).strip()
                        for c in (positive.conditions or ())
                        if str(c).strip() != guard_text
                    ]
                    for fallback in fallbacks:
                        if fallback is positive or id(fallback) in pre_drop_ids:
                            continue
                        fallback_conditions = [
                            str(c).strip() for c in (fallback.conditions or ())
                        ]
                        if negated_guard not in fallback_conditions:
                            continue
                        fallback_rest = [
                            c for c in fallback_conditions if c != negated_guard
                        ]
                        if (
                            fallback_rest == positive_rest
                            and dict(fallback.texture_refs) == dict(positive.texture_refs)
                        ):
                            pre_drop_ids.add(id(positive))
                            fallback.conditions = [
                                cond
                                for cond in (fallback.conditions or ())
                                if str(cond).strip() != negated_guard
                            ]
                            break
                    if id(positive) in pre_drop_ids:
                        break
        if pre_drop_ids:
            component.draws = [
                draw for draw in component.draws if id(draw) not in pre_drop_ids
            ]
            dropped += len(pre_drop_ids)

        groups: dict[tuple[int, int, bool, str], list] = {}
        for draw in component.draws:
            ib_name = str((getattr(draw, 'resources', None) or {}).get('ib', ''))
            groups.setdefault(
                (int(draw.first), int(draw.count), bool(draw.ttl), ib_name), []
            ).append(draw)
        drop_ids: set[int] = set()
        drop_target_by_id: dict[int, int] = {}
        strip_terms_by_id: dict[int, set[str]] = {}
        draw_by_id: dict[int, Any] = {}
        for draws in groups.values():
            if len(draws) < 2:
                continue
            variants = []
            for draw in draws:
                draw_by_id[id(draw)] = draw
                pos_s, neg_s, rest = _shader_terms(draw.conditions)
                variants.append((draw, pos_s, neg_s, rest))
            for draw, pos_s, _neg_s, rest in variants:
                if not pos_s:
                    continue
                rest_set = set(rest)
                for other, _other_pos, other_neg, other_rest in variants:
                    if other is draw or id(other) in drop_ids:
                        continue
                    shared_preds = [
                        pred for pred in pos_s if pred in other_neg
                    ]
                    if not shared_preds:
                        continue
                    exact_match = other_rest == rest
                    subset_match = (
                        set(other_rest).issubset(rest_set)
                        and dict(other.texture_refs) == dict(draw.texture_refs)
                    )
                    if exact_match or subset_match:
                        drop_ids.add(id(draw))
                        drop_target_by_id[id(draw)] = id(other)
                        for pred in shared_preds:
                            strip_terms_by_id.setdefault(
                                id(other), set()
                            ).add(other_neg[pred])
                        break
        redirected_strip_terms: dict[int, set[str]] = {}
        for other_id, raw_terms in strip_terms_by_id.items():
            survivor_id = other_id
            seen_targets: set[int] = set()
            while survivor_id in drop_ids and survivor_id in drop_target_by_id:
                if survivor_id in seen_targets:
                    break
                seen_targets.add(survivor_id)
                survivor_id = drop_target_by_id[survivor_id]
            if survivor_id in drop_ids:
                continue
            redirected_strip_terms.setdefault(survivor_id, set()).update(raw_terms)

        for other_id, raw_terms in redirected_strip_terms.items():
            if other_id in drop_ids:
                continue
            other_draw = draw_by_id[other_id]
            rewritten_conditions = []
            for condition in other_draw.conditions:
                rewritten = str(condition)
                for term in raw_terms:
                    rewritten = _remove_condition_term(rewritten, term)
                if rewritten.strip():
                    rewritten_conditions.append(rewritten)
            other_draw.conditions = rewritten_conditions
        if drop_ids:
            component.draws = [
                draw for draw in component.draws if id(draw) not in drop_ids
            ]
            dropped += len(drop_ids)

        implementation_groups: dict[tuple, list] = {}
        for draw in component.draws:
            resources_key = tuple(
                sorted((getattr(draw, 'resources', None) or {}).items())
            )
            textures_key = tuple(
                sorted((getattr(draw, 'texture_refs', None) or {}).items())
            )
            implementation_groups.setdefault(
                (
                    int(draw.first),
                    int(draw.count),
                    bool(draw.ttl),
                    resources_key,
                    textures_key,
                ),
                [],
            ).append(draw)
        runtime_drop_ids: set[int] = set()
        for impl_draws in implementation_groups.values():
            if len(impl_draws) < 2:
                continue
            by_stripped_conditions: dict[tuple[str, ...], list] = {}
            for draw in impl_draws:
                stripped_conditions = _strip_runtime_implementation_conditions(
                    draw.conditions
                )
                by_stripped_conditions.setdefault(stripped_conditions, []).append(draw)
            for stripped_conditions, equivalent_draws in by_stripped_conditions.items():
                if len(equivalent_draws) < 2:
                    continue
                survivor = equivalent_draws[0]
                survivor.conditions = list(stripped_conditions)
                runtime_drop_ids.update(
                    id(draw) for draw in equivalent_draws[1:]
                )
        if runtime_drop_ids:
            component.draws = [
                draw
                for draw in component.draws
                if id(draw) not in runtime_drop_ids
            ]
            dropped += len(runtime_drop_ids)
    return dropped
