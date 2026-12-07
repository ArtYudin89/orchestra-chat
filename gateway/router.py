"""Quota-aware automatic model & effort router for the unified orchestra chat."""
import re


EXHAUSTED_THRESHOLD = 1.0
LOW_THRESHOLD = 20.0
PLENTY_THRESHOLD = 40.0

SENSITIVE_RE = re.compile(
    r"(?:decomp|disasm|reverse|реверс|"
    r"бинарник|патч|patch\s+all|ineligible|bypass|обход\s+dpi|\bdpi\b|sing-box|"
    r"karing|\bvpn\b|xray|vless|wireguard|crack|decrypt|unpack|обфуск|инжекц)",
    re.IGNORECASE,
)
HUMAN_TEXT_RE = re.compile(
    r"(?:\bпд\b|проектный\s+документ|confluence|описани[ея]\s+задач|"
    r"ответ\s+аудитор|письм[оа]|текст\s+для\s+(?:люд|команд|jira)|"
    r"вычит[а-я]+|перепиш[иа]|упрост[иа]\s+(?:пд|текст)|читаем[оаы]|резюме\s+для)",
    re.IGNORECASE,
)
REVIEW_RE = re.compile(
    r"(?:ревью|review|аудит|проверь\s+(?:mr|мр|код|решени|план|дифф|правк|кодекс)|"
    r"замечани[яй]\s+аудит|перекр[её]стн|второе\s+мнение|контрол[ья]\s+кодекс|"
    r"merge_requests|!\d{3,6})",
    re.IGNORECASE,
)
CODE_HARD_RE = re.compile(
    r"(?:архитектур|дедлок|deadlock|зависает|утечк|рефакторинг|миграц|"
    r"непонятн[а-я]+\s+(?:ошибк|баг|причин)|handoff|plan\.md|многофайл|"
    r"спроектир|переработ[а-я]+\s+(?:схем|архитектур|подход)|сквозн[а-я]+\s+проверк)",
    re.IGNORECASE,
)
CODE_HINT_RE = re.compile(
    r"(?:bsl|xbsl|mr|git|commit|diff|"
    r"python|node|sql|ssh|vds|pult|пульт|оркестр|скрипт|код|баг|ошибк|тест|"
    r"правк|файл|\.py\b|\.js\b|\.cjs\b|\.ts\b|\.json\b|\.bsl\b|\.xbsl\b)",
    re.IGNORECASE,
)

TASK_LABELS = {
    "sensitive": "защита / системный разбор",
    "human_text": "текст для людей / ПД",
    "review": "ревью / контроль решений",
    "code_hard": "сложная разработка / архитектура",
    "code_normal": "разработка / инфраструктура",
    "quick": "быстрый вопрос",
}


def extract_pool_quotas(quota_projection):
    """Return remaining percent per logical subscription pool (5 pools)."""
    pools = {
        "codex": {"remaining": None, "exhausted": False, "stale": False},
        "antigravity:gemini": {"remaining": None, "exhausted": False, "stale": False},
        "antigravity:3p": {"remaining": None, "exhausted": False, "stale": False},
        "claude": {"remaining": None, "exhausted": False, "stale": False},
        "kimi": {"remaining": None, "exhausted": False, "stale": False},
    }
    providers = (quota_projection or {}).get("providers") or []
    for item in providers:
        prov = item.get("provider")
        status = item.get("status")
        stale = bool(item.get("stale"))
        windows = item.get("windows") or []
        if prov == "google":
            for win in windows:
                wid = str(win.get("id") or "").lower()
                group = str(win.get("group") or "").lower()
                if wid.startswith("3p-") or "claude" in group or "gpt" in group:
                    key = "antigravity:3p"
                elif wid.startswith("gemini-") or "gemini" in group:
                    key = "antigravity:gemini"
                else:
                    continue
                rem = win.get("remaining_pct")
                if isinstance(rem, (int, float)):
                    cur = pools[key]["remaining"]
                    pools[key]["remaining"] = rem if cur is None else min(cur, rem)
                    if rem <= EXHAUSTED_THRESHOLD and not stale:
                        pools[key]["exhausted"] = True
                pools[key]["stale"] = pools[key]["stale"] or stale
        elif prov in pools:
            for win in windows:
                rem = win.get("remaining_pct")
                if isinstance(rem, (int, float)):
                    cur = pools[prov]["remaining"]
                    pools[prov]["remaining"] = rem if cur is None else min(cur, rem)
                    if rem <= EXHAUSTED_THRESHOLD and not stale:
                        pools[prov]["exhausted"] = True
            if status == "exhausted" and not stale:
                pools[prov]["exhausted"] = True
            pools[prov]["stale"] = stale
    return pools


def classify_task(text="", attachments=None, cwd=""):
    """Classify user prompt into one of 6 routing classes."""
    body = (text or "").strip()
    att_list = attachments if isinstance(attachments, list) else []
    combined = body + (" " + str(cwd) if cwd else "")
    if SENSITIVE_RE.search(combined):
        return "sensitive", TASK_LABELS["sensitive"]
    if HUMAN_TEXT_RE.search(body):
        return "human_text", TASK_LABELS["human_text"]
    if REVIEW_RE.search(body):
        return "review", TASK_LABELS["review"]
    if CODE_HARD_RE.search(body) or len(body) > 600 or len(att_list) >= 3:
        return "code_hard", TASK_LABELS["code_hard"]
    if len(body) <= 180 and not att_list and not CODE_HINT_RE.search(body):
        return "quick", TASK_LABELS["quick"]
    return "code_normal", TASK_LABELS["code_normal"]


def _pick_model_and_effort(entry, preferred_models, preferred_effort):
    models = entry.get("models") or []
    by_id = {m.get("id"): m for m in models if isinstance(m, dict) and m.get("id")}
    chosen_id = next((mid for mid in preferred_models if mid in by_id), "")
    if not chosen_id:
        default_id = entry.get("default_model") or ""
        chosen_id = default_id if default_id in by_id else (next(iter(by_id), default_id))
    model_obj = by_id.get(chosen_id) or {}
    efforts = list(model_obj.get("efforts") or [])
    if not efforts:
        return chosen_id, ""
    if preferred_effort in efforts:
        return chosen_id, preferred_effort
    # Graceful degradation toward nearest supported effort.
    order = ["low", "medium", "high", "xhigh", "max", "ultra"]
    if preferred_effort in order:
        idx = order.index(preferred_effort)
        for delta in range(1, len(order)):
            for cand_idx in (idx - delta, idx + delta):
                if 0 <= cand_idx < len(order) and order[cand_idx] in efforts:
                    return chosen_id, order[cand_idx]
    default_eff = entry.get("default_effort") or ""
    return chosen_id, (default_eff if default_eff in efforts else efforts[0])


def _pick_mode(entry, requested_mode):
    modes = [m.get("id") for m in (entry.get("permission_modes") or []) if isinstance(m, dict)]
    if requested_mode and requested_mode in modes:
        return requested_mode
    return "default" if ("default" in modes or not modes) else modes[0]


def _candidates_for(task_class, pools):
    codex_rem = pools["codex"]["remaining"]
    gem_rem = pools["antigravity:gemini"]["remaining"]
    tp_rem = pools["antigravity:3p"]["remaining"]
    claude_rem = pools["claude"]["remaining"]

    codex_eff = "max" if (codex_rem is None or codex_rem >= PLENTY_THRESHOLD) else "high"
    gem_eff = "high" if (gem_rem is None or gem_rem >= PLENTY_THRESHOLD) else "medium"
    tp_text_models = (
        ["claude-opus-5-5", "claude-sonnet-5-5"]
        if (tp_rem is None or tp_rem >= LOW_THRESHOLD)
        else ["claude-sonnet-5-5", "claude-opus-5-5"]
    )
    claude_text_models = (
        ["claude-opus-5-5", "claude-sonnet-5-5"]
        if (claude_rem is None or claude_rem >= PLENTY_THRESHOLD)
        else ["claude-sonnet-5-5", "claude-opus-5-5"]
    )

    if task_class == "sensitive":
        return [
            ("kimi", "kimi", ["kimi-code/k3.1-pro"], "max", "Kimi 3.1 Pro (max) — без ложных отказов защиты"),
            ("codex", "codex", ["gpt-6.2-sol", "gpt-6.1-sol"], "high", "резерв: Codex sol high"),
            ("antigravity", "antigravity:gemini", ["gemini-4-neon", "gemini-4-carbon"], "high", "резерв: Antigravity Gemini"),
        ]
    if task_class == "human_text":
        return [
            ("antigravity", "antigravity:3p", tp_text_models, "high", "отдельный пул Claude в Antigravity (3p), не тратит Claude Pro"),
            ("claude", "claude", claude_text_models, "high", "Claude Pro для читаемого текста"),
            ("kimi", "kimi", ["kimi-code/k3.1-pro"], "max", "Kimi 3.1 Pro (max) — черновик текста со сверкой фактов"),
            ("antigravity", "antigravity:gemini", ["gemini-4-neon"], "high", "резерв: Gemini 4 Neon"),
        ]
    if task_class == "review":
        return [
            ("antigravity", "antigravity:gemini", ["gemini-4-neon", "gemini-4-carbon"], "high", "Antigravity Gemini контролирует решения и простоту подхода"),
            ("antigravity", "antigravity:3p", ["claude-opus-5-5", "claude-sonnet-5-5"], "high", "независимое ревью через Claude (пул 3p)"),
            ("codex", "codex", ["gpt-6.2-sol", "gpt-6.1-sol"], "max", "ревью через Codex sol max"),
            ("kimi", "kimi", ["kimi-code/k3.1-pro"], "max", "ревью через Kimi 3.1 Pro (max)"),
        ]
    if task_class == "code_hard":
        gem_hard_models = (
            ["gemini-4-carbon", "gemini-4-neon"]
            if (gem_rem is not None and gem_rem >= 60.0)
            else ["gemini-4-neon", "gemini-4-carbon"]
        )
        return [
            ("codex", "codex", ["gpt-6.2-sol", "gpt-6.1-sol"], "max", "Codex sol max для сложной задачи (бережем astra max)"),
            ("antigravity", "antigravity:gemini", gem_hard_models, "high", "Antigravity Gemini для сложной задачи"),
            ("antigravity", "antigravity:3p", ["claude-opus-5-5", "claude-sonnet-5-5"], "high", "Claude Opus (пул 3p) для архитектуры и сложного кода"),
            ("kimi", "kimi", ["kimi-code/k3.1-pro"], "max", "Kimi 3.1 Pro (max) как резерв"),
        ]
    if task_class == "quick":
        return [
            ("codex", "codex", ["gpt-6.2-sol", "gpt-6.1-sol"], "medium", "быстрый ответ без перерасхода на max/xhigh"),
            ("antigravity", "antigravity:gemini", ["gemini-4-neon", "gemini-4-hydrogen"], "low", "быстрый ответ в Gemini без перерасхода недели"),
            ("kimi", "kimi", ["kimi-code/k3.1-pro"], "max", "Kimi 3.1 Pro (max)"),
        ]
    # code_normal
    return [
        ("codex", "codex", ["gpt-6.2-sol", "gpt-6.1-sol"], codex_eff, "основной инженерный пул Codex"),
        ("antigravity", "antigravity:gemini", ["gemini-4-neon", "gemini-4-hydrogen"], gem_eff, "Antigravity Gemini"),
        ("antigravity", "antigravity:3p", ["claude-sonnet-5-5", "claude-opus-5-5"], "high", "Claude (пул 3p)"),
        ("kimi", "kimi", ["kimi-code/k3.1-pro"], "max", "Kimi 3.1 Pro (max)"),
    ]


def choose_route(catalog_models, quota_projection, *, text="", attachments=None, cwd="", requested_mode="default"):
    """Select provider, model, effort, permission mode, reviewer and fallback."""
    by_provider = {m["provider"]: m for m in (catalog_models or []) if isinstance(m, dict) and m.get("provider")}
    pools = extract_pool_quotas(quota_projection)
    task_class, task_label = classify_task(text, attachments, cwd)
    candidates = _candidates_for(task_class, pools)

    viable = []
    skipped = []
    for provider, pool_key, pref_models, pref_effort, why in candidates:
        entry = by_provider.get(provider)
        if not entry or not entry.get("supported") or not entry.get("available"):
            skipped.append((provider, "недоступен"))
            continue
        if entry.get("busy"):
            skipped.append((provider, "занят"))
            continue
        pool = pools.get(pool_key, {})
        if pool.get("exhausted"):
            skipped.append((provider, f"пул {pool_key} исчерпан"))
            continue
        model_id, effort = _pick_model_and_effort(entry, pref_models, pref_effort)
        mode = _pick_mode(entry, requested_mode)
        viable.append({
            "provider": provider,
            "pool": pool_key,
            "model": model_id,
            "effort": effort,
            "mode": mode,
            "why": why,
            "remaining_pct": pool.get("remaining"),
        })

    if not viable:
        # Last-resort fallback: pick any supported, available, non-busy provider.
        for entry in catalog_models or []:
            if entry.get("supported") and entry.get("available") and not entry.get("busy"):
                model_id, effort = _pick_model_and_effort(entry, [], entry.get("default_effort") or "")
                viable.append({
                    "provider": entry["provider"],
                    "pool": entry["provider"],
                    "model": model_id,
                    "effort": effort,
                    "mode": _pick_mode(entry, requested_mode),
                    "why": "все приоритетные пулы исчерпаны или заняты — выбран доступный резерв",
                    "remaining_pct": None,
                })
                break

    if not viable:
        return None

    chosen = viable[0]
    fallback = viable[1] if len(viable) > 1 else None

    # Add a second review for engineering tasks when a separate pool is available.
    reviewer = None
    if chosen["provider"] == "codex" and task_class in ("code_hard", "code_normal"):
        agy = by_provider.get("antigravity")
        gem_pool = pools.get("antigravity:gemini", {})
        if agy and agy.get("supported") and agy.get("available") and not agy.get("busy") and not gem_pool.get("exhausted"):
            rev_model, rev_effort = _pick_model_and_effort(
                agy, ["gemini-4-neon", "gemini-4-carbon"], "high" if task_class == "code_hard" else "medium"
            )
            reviewer = {
                "provider": "antigravity",
                "model": rev_model,
                "effort": rev_effort,
                "reason": "Контроль хода работы и простоты решений Codex",
            }

    reason_parts = [f"{task_label}: {chosen['why']}"]
    if chosen["remaining_pct"] is not None:
        reason_parts.append(f"остаток пула {round(chosen['remaining_pct'])}%")
    return {
        "provider": chosen["provider"],
        "pool": chosen["pool"],
        "model": chosen["model"],
        "effort": chosen["effort"],
        "mode": chosen["mode"],
        "task_class": task_class,
        "task_label": task_label,
        "reason": " · ".join(reason_parts),
        "reviewer": reviewer,
        "fallback": (
            {"provider": fallback["provider"], "model": fallback["model"], "effort": fallback["effort"]}
            if fallback else None
        ),
        "pools": {k: v["remaining"] for k, v in pools.items()},
    }
