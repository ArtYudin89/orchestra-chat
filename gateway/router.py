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
    r"ответ\s+аудитор|письм[оа]|текст\s+для\s+(?:тан|люд|команд|жир|jira)|"
    r"вычит[а-я]+|перепиш[иа](?:те)?\b"
    r"(?!\s+(?:(?:эту|этот)\s+)?(?:функци\w*|метод\w*|обработчик\w*|скрипт\w*|модул\w*|класс\w*|код)\b)|"
    r"упрост[иа]\s+(?:пд|текст)|читаем[оаы]|резюме\s+для)",
    re.IGNORECASE,
)
REVIEW_RE = re.compile(
    r"(?:ревью|review|аудит|(?:пере|пепе)?проверь(?:\s+(?:mr|мр|код|решени|план|дифф|правк|кодекс|его|е[её]|за\s+ним|работ|сесси))?|"
    r"замечани[яй]\s+аудит|перекр[её]стн|второе\s+мнение|контрол[ья]\s+кодекс|"
    r"забуксовал|застрял|подскажи\s+решени|merge_requests|!\d{3,6})",
    re.IGNORECASE,
)
CODE_HARD_RE = re.compile(
    r"(?:архитектур|дедлок|deadlock|зависает|утечк|рефакторинг|миграц|"
    r"непонятн[а-я]+\s+(?:ошибк|баг|причин)|handoff|plan\.md|многофайл|"
    r"спроектир|переработ[а-я]+\s+(?:схем|архитектур|подход)|сквозн[а-я]+\s+проверк)",
    re.IGNORECASE,
)
CODE_HINT_RE = re.compile(
    r"(?:1с|1c|fresh|dev-ai|ayud|stlext|mc-\d|plus|bsl|xbsl|mr|git|commit|diff|"
    r"python|node|sql|ssh|vds|pult|пульт|оркестр|скрипт|код|баг|ошибк|тест|"
    r"правк|файл|\.py\b|\.js\b|\.cjs\b|\.ts\b|\.json\b|\.bsl\b|\.xbsl\b)",
    re.IGNORECASE,
)
EDIT_REQUEST_RE = re.compile(
    r"(?:^|[.!?;,\n]\s*|\b(?:и|затем)\s+)(?:пожалуйста[,\s]+)?"
    r"(?:в\s+[^!?\n;]{1,70}\s+)?"
    r"(?:добавь|исправь|измени|поправь|убери|замени|перепиши|внеси|реализуй)(?:те)?\b",
    re.IGNORECASE,
)
PROJECT_OBJECT_RE = re.compile(
    r"\b(?:форм[аеуы]|кнопк\w*|флаж(?:ок|к\w*)|интерфейс\w*|компонент\w*|"
    r"настройк\w*|проект\w*|репозитори\w*|функци\w*|метод\w*|обработчик\w*|модул\w*|"
    r"json|api)\b",
    re.IGNORECASE,
)
EXPLANATION_REQUEST_RE = re.compile(
    r"^(?:пожалуйста[,\s]+)?(?:(?:подскажи|скажи)(?:те)?[,\s]+)?"
    r"(?:как|объясни(?:те)?|что\s+(?:значит|означает|такое))\b",
    re.IGNORECASE,
)
PROJECT_LOOKUP_RE = re.compile(
    r"\b(?:по\s+(?:коду|логам)|в\s+(?:(?:этом|нашем)\s+)?(?:репозитории|исходниках|коде)|"
    r"открой|посмотри|найди|запусти|покажи\s+(?:код|diff|дифф))\b",
    re.IGNORECASE,
)
DECLINED_REVIEW_RE = re.compile(r"\bне\s+(?:делай|проводи)(?:те)?\s+(?:ревью|review)\b", re.IGNORECASE)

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
    edit = EDIT_REQUEST_RE.search(body)
    project_edit = edit and (CODE_HINT_RE.search(body) or PROJECT_OBJECT_RE.search(body))
    review_text = DECLINED_REVIEW_RE.sub("", body) if project_edit else body
    if REVIEW_RE.search(review_text):
        return "review", TASK_LABELS["review"]
    if CODE_HARD_RE.search(body) or len(body) > 600 or len(att_list) >= 3:
        return "code_hard", TASK_LABELS["code_hard"]
    if len(body) <= 180 and not att_list and not project_edit:
        if EXPLANATION_REQUEST_RE.match(body):
            if not edit and not PROJECT_LOOKUP_RE.search(body):
                return "quick", TASK_LABELS["quick"]
        elif not CODE_HINT_RE.search(body):
            return "quick", TASK_LABELS["quick"]
    return "code_normal", TASK_LABELS["code_normal"]


_CODEX_FAMILY_RE = re.compile(r"^gpt-\d+(?:\.\d+)*-(sol|astra)$", re.I)
_VERSION_RE = re.compile(r"\d+")


def _latest_codex_family(by_id, family):
    fam = (family or "").strip().lower()
    suffix = "-" + fam
    matches = []
    for idx, mid in enumerate(by_id):
        low = mid.lower()
        if low.endswith(suffix) and "preview" not in low and _CODEX_FAMILY_RE.fullmatch(mid):
            ver = tuple(int(x) for x in _VERSION_RE.findall(mid)) or (0,)
            matches.append((ver, -idx, mid))
    if not matches:
        return ""
    matches.sort(reverse=True)
    return matches[0][2]


def _pick_model_and_effort(entry, preferred_models, preferred_effort):
    models = entry.get("models") or []
    by_id = {m.get("id"): m for m in models if isinstance(m, dict) and m.get("id")}
    chosen_id = ""
    for mid in preferred_models:
        if isinstance(mid, str) and mid.startswith("family:"):
            chosen_id = _latest_codex_family(by_id, mid.split(":", 1)[1])
            if chosen_id:
                break
        elif mid in by_id:
            chosen_id = mid
            break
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
    if requested_mode and requested_mode != "default" and requested_mode in modes:
        return requested_mode
    if entry.get("default_mode") in modes:
        return entry["default_mode"]
    return "default" if ("default" in modes or not modes) else modes[0]


def _candidates_for(task_class, pools):
    codex_rem = pools["codex"]["remaining"]
    gem_rem = pools["antigravity:gemini"]["remaining"]
    tp_rem = pools["antigravity:3p"]["remaining"]
    claude_rem = pools["claude"]["remaining"]

    codex_eff = "max" if (codex_rem is None or codex_rem >= PLENTY_THRESHOLD) else "xhigh"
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
            ("codex", "codex", ["family:sol", "gpt-6.2-sol", "gpt-6.1-sol"], "high", "резерв: Codex sol high"),
            ("antigravity", "antigravity:gemini", ["gemini-4-neon", "gemini-4-carbon"], "high", "резерв: Antigravity Gemini"),
        ]
    if task_class == "human_text":
        return [
            ("antigravity", "antigravity:3p", tp_text_models, "xhigh", "отдельный пул Claude в Antigravity (3p), не тратит Claude Pro"),
            ("claude", "claude", claude_text_models, "xhigh", "Claude Pro для читаемого текста"),
            ("kimi", "kimi", ["kimi-code/k3.1-pro"], "max", "Kimi 3.1 Pro (max) — черновик текста со сверкой фактов"),
            ("antigravity", "antigravity:gemini", ["gemini-4-neon"], "high", "резерв: Gemini 4 Neon (high)"),
        ]
    if task_class == "review":
        return [
            ("antigravity", "antigravity:gemini", ["gemini-4-neon", "gemini-4-carbon"], "high", "Antigravity Gemini контролирует решения и простоту подхода (+ второе мнение Claude Opus 5.5)"),
            ("antigravity", "antigravity:3p", ["claude-opus-5-5", "claude-sonnet-5-5"], "xhigh", "независимое ревью через Claude Opus 5.5 (пул 3p)"),
            ("claude", "claude", ["claude-opus-5-5", "claude-sonnet-5-5"], "xhigh", "ревью через Claude Pro Opus 5.5"),
            ("codex", "codex", ["family:sol", "gpt-6.2-sol", "gpt-6.1-sol"], "max", "ревью через Codex sol max"),
            ("kimi", "kimi", ["kimi-code/k3.1-pro"], "max", "ревью через Kimi 3.1 Pro (max)"),
        ]
    if task_class == "code_hard":
        gem_hard_models = (
            ["gemini-4-carbon", "gemini-4-neon"]
            if (gem_rem is not None and gem_rem >= 60.0)
            else ["gemini-4-neon", "gemini-4-carbon"]
        )
        return [
            ("codex", "codex", ["family:sol", "gpt-6.2-sol", "gpt-6.1-sol"], "max", "Codex sol max для сложной задачи (бережем astra max)"),
            ("antigravity", "antigravity:gemini", gem_hard_models, "high", "Antigravity Gemini для сложной задачи"),
            ("antigravity", "antigravity:3p", ["claude-opus-5-5", "claude-sonnet-5-5"], "xhigh", "Claude Opus (пул 3p) для архитектуры и сложного кода"),
            ("kimi", "kimi", ["kimi-code/k3.1-pro"], "max", "Kimi 3.1 Pro (max) как резерв"),
        ]
    if task_class == "quick":
        quick_pool = [
            ("codex", "codex", ["family:sol", "gpt-6.2-sol", "gpt-6.1-sol"], "medium", "наибольший остаток квот (medium)"),
            ("antigravity", "antigravity:gemini", ["gemini-4-neon", "gemini-4-hydrogen"], "medium", "наибольший остаток квот (medium)"),
            ("antigravity", "antigravity:3p", ["claude-sonnet-5-5", "claude-opus-5-5"], "medium", "наибольший остаток квот (medium)"),
            ("claude", "claude", ["claude-sonnet-5-5", "claude-opus-5-5"], "medium", "наибольший остаток квот (medium)"),
            ("kimi", "kimi", ["kimi-code/k3.1-pro"], "medium", "наибольший остаток квот"),
        ]
        quick_pool.sort(
            key=lambda item: (
                pools[item[1]]["remaining"] is not None,
                pools[item[1]]["remaining"] if pools[item[1]]["remaining"] is not None else -1.0,
            ),
            reverse=True,
        )
        return quick_pool
    # code_normal
    return [
        ("codex", "codex", ["family:sol", "gpt-6.2-sol", "gpt-6.1-sol"], codex_eff, "основной инженерный пул Codex"),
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
        # Last-resort fallback: pick any supported, available, non-busy provider (never Codex for human_text).
        for entry in catalog_models or []:
            if task_class == "human_text" and entry.get("provider") == "codex":
                continue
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

    # Artem's rules:
    # - Codex tends to overcomplicate -> Antigravity Gemini controls Codex's approach.
    # - Review pairs Antigravity Gemini (high) + Claude Opus 5.5 (xhigh).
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
    elif task_class == "review" and chosen["pool"] == "antigravity:gemini":
        for rev_prov, rev_pool in (("antigravity", "antigravity:3p"), ("claude", "claude")):
            entry = by_provider.get(rev_prov)
            pool = pools.get(rev_pool, {})
            if entry and entry.get("supported") and entry.get("available") and not entry.get("busy") and not pool.get("exhausted"):
                rev_model, rev_effort = _pick_model_and_effort(entry, ["claude-opus-5-5"], "xhigh")
                reviewer = {
                    "provider": rev_prov,
                    "model": rev_model,
                    "effort": rev_effort,
                    "reason": "Второе мнение при ревью (Claude Opus 5.5)",
                }
                break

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
