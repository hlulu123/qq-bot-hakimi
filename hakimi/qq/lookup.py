"""Read-only multi-round lookup executor for ``[[QQ:skill]]``, ``[[QQ:wiki]]``, and ``[[QQ:history]]``.

Security & architectural guarantees (MEM-C7, Red P1-1, Round-2 P1-5):
- Python 3.9+ stdlib + Architecture B Layer 0/1/root domain helpers ONLY.
  NEVER imports ``hakimi.acp``, ``hakimi.daemons``, or ``webui``.
- Hard-binds every lookup to the verified current ``chat_key`` — model-supplied
  ``group_id`` / ``user_id`` / ``chat_key`` arguments can NEVER escape the active chat.
- Enforces BOTH ``bot_permissions`` AND ``enabled_plugins`` BEFORE executing each directive.
- Neutralizes untrusted lookup payloads and wraps each result ONCE in ``<data src=...>...</data>``.
- Normalizes returned history images exclusively via ``download_public_bytes`` + ``normalize_image_fn``
  (dropping images on failure; NEVER falls back to raw base64).
"""
from __future__ import annotations

import asyncio
import inspect
import re
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Set, Tuple

import chat_history as _chat_history
from hakimi.infra import http as _http
from hakimi.infra import outbound_protocol as _outbound
from hakimi.infra import permissions as _perm
from hakimi.infra import sanitize as _san
from hakimi.store import runtime_db as _rdb
import skill_cards as _skill_cards
import user_memory as _user_memory

_SUMMARY_MSG_ID_RE = re.compile(r"\[#([A-Za-z0-9:_-]{1,40})\]")
_SAFE_MID_RE = re.compile(r"[^A-Za-z0-9:_-]")
# Without this the model stops at an empty lookup and answers "never heard of it".
WEB_SEARCH_TIP = "记录里没有、又不是群友或群里的事，就接着用 search_web 上网查，别直接说没听过"


def _bind_chat_scope(
    chat_key: str,
    is_group: bool,
    group_id: str,
    user_id: str,
) -> Tuple[str, bool, str, str]:
    """Derive canonical chat scope strictly bound to ``chat_key``."""
    ck = str(chat_key or "").strip()
    if ck.startswith("g:"):
        gid = ck[2:].strip()
        return f"g:{gid}", True, gid, str(user_id or "").strip()
    if ck.startswith("dm:"):
        uid = ck[3:].strip()
        return f"dm:{uid}", False, "", uid
    if is_group:
        gid = str(group_id or "").strip()
        return (f"g:{gid}" if gid else ""), True, gid, str(user_id or "").strip()
    uid = str(user_id or "").strip()
    return (f"dm:{uid}" if uid else ""), False, "", uid


def _plugin_flag(enabled_plugins: Mapping[str, bool], *keys: str, default: bool = True) -> bool:
    for k in keys:
        if k in enabled_plugins and not bool(enabled_plugins[k]):
            return False
    return default


async def _normalize_history_images(
    urls: Iterable[str],
    *,
    normalize_image_fn: Optional[Callable],
    max_images: int = 2,
) -> List[Dict[str, Any]]:
    """Download public history image URLs and normalize via ``normalize_image_fn`` (drop on failure)."""
    if normalize_image_fn is None or max_images <= 0:
        return []
    out: List[Dict[str, Any]] = []
    seen_urls: Set[str] = set()
    for raw_url in urls:
        if len(out) >= max_images:
            break
        u = str(raw_url or "").strip()
        if not u or u in seen_urls or not u.startswith(("http://", "https://")):
            continue
        seen_urls.add(u)
        try:
            raw, mime, _err = await asyncio.to_thread(
                _http.download_public_bytes,
                u,
                timeout=8.0,
                max_bytes=12 * 1024 * 1024,
                allow_fake_ip_qq_media=True,
            )
        except Exception:
            continue
        if not raw:
            continue
        try:
            res = normalize_image_fn(raw)
            if inspect.isawaitable(res):
                res = await res
            if isinstance(res, dict) and res.get("ok") and res.get("b64"):
                out.append({
                    "type": "image",
                    "mimeType": str(res.get("mime") or mime or "image/jpeg"),
                    "data": str(res["b64"]),
                })
        except Exception:
            # Fail-closed: NEVER fall back to raw base64
            continue
    return out


async def execute_lookup_bundle(
    bundle: _outbound.LookupBundle,
    *,
    chat_key: str,
    is_group: bool,
    group_id: str,
    user_id: str,
    actor_role: str,
    is_global_admin: bool,
    bot_qq_id: str,
    peer_uids: Iterable[str],
    allowed_caps: Set[str],
    enabled_plugins: Mapping[str, bool],
    runtime_db_path: str,
    mem_db_path: str,
    napcat_tuple_call: Optional[Callable] = None,
    seen_queries: Optional[Set[str]] = None,
    loaded_skills: Optional[Set[str]] = None,
    normalize_image_fn: Optional[Callable] = None,
    max_wiki: int = 2,
    max_history: int = 2,
) -> Dict[str, Any]:
    """Execute whitelisted read-only lookup directives strictly scoped to ``chat_key``."""
    bound_ck, eff_is_group, eff_gid, eff_uid = _bind_chat_scope(chat_key, is_group, group_id, user_id)
    if bundle is None or not getattr(bundle, "has_any", False) or not bound_ck:
        return {"text": "", "images": [], "has_taint": False, "taint_reasons": [], "executed": 0}

    plugins_map: Dict[str, bool] = {str(k): bool(v) for k, v in (enabled_plugins or {}).items()}
    seen: Set[str] = seen_queries if seen_queries is not None else set()
    loaded: Set[str] = loaded_skills if loaded_skills is not None else set()
    policy = _perm.load_policy_snapshot()

    # Enforce bot_permissions strictly on top of caller-supplied allowed_caps
    perm_gid = eff_gid if eff_is_group else None
    perm_is_dm = not eff_is_group
    eff_allowed_caps: Set[str] = set()
    for cap in (allowed_caps or set()):
        if _perm.is_allowed(
            cap,
            actor_role=actor_role,
            group_id=perm_gid,
            is_dm=perm_is_dm,
            policy=policy,
            is_global_admin=is_global_admin,
        ):
            eff_allowed_caps.add(cap)

    history_plugin_on = _plugin_flag(plugins_map, "history_lookup", "chat_history_lookup", default=True)
    memory_plugin_on = _plugin_flag(plugins_map, "memory_recall", default=True)
    vision_plugin_on = _plugin_flag(plugins_map, "multimodal_vision", default=True)

    history_perm_ok = (
        history_plugin_on
        and ("chat_history_lookup" in eff_allowed_caps)
        and _perm.is_allowed(
            "chat_history_lookup",
            actor_role=actor_role,
            group_id=perm_gid,
            is_dm=perm_is_dm,
            policy=policy,
            is_global_admin=is_global_admin,
        )
    )

    sections: List[str] = []
    images: List[Dict[str, Any]] = []
    taint_reasons: List[str] = []
    has_taint = False
    executed = 0

    def _add_taint(reason: str) -> None:
        nonlocal has_taint
        has_taint = True
        if reason and reason not in taint_reasons:
            taint_reasons.append(reason)

    # ------------------------------------------------------------------
    # 1. [[QQ:skill ...]] — Trusted local skill cards (permission-filtered)
    # ------------------------------------------------------------------
    if bundle.skill:
        parsed_skills = _skill_cards.extract_skill_directives("\n".join(bundle.skill))
        req_ids: List[str] = []
        for item in parsed_skills:
            cid = str(item.get("card_id") or "").strip().lower()
            if cid and cid not in loaded and cid not in req_ids:
                req_ids.append(cid)
        if req_ids:
            loaded_pairs, denied_ids = _skill_cards.load_cards(
                req_ids,
                eff_allowed_caps,
                enabled_plugins=plugins_map,
            )
            for cid, body in loaded_pairs:
                loaded.add(cid)
                sections.append(body)
                executed += 1
            if denied_ids:
                safe_denied = [
                    _san.neutralize_untrusted_delimiters(str(d))
                    for d in denied_ids
                    if str(d or "").strip()
                ]
                if safe_denied:
                    sections.append(f"[技能卡未授权或未启用: {', '.join(safe_denied)}]")

    # ------------------------------------------------------------------
    # 2. [[QQ:wiki ...]] — Scoped Layer-2/3 memory wiki query
    # ------------------------------------------------------------------
    if bundle.wiki:
        parsed_wikis = _skill_cards.extract_wiki_directives("\n".join(bundle.wiki))
        if not memory_plugin_on:
            sections.append("<data src=wiki>\n[知识页]\n（长期记忆查阅已关闭）\n</data>")
        else:
            wiki_run = 0
            peer_list = [str(p).strip() for p in (peer_uids or ()) if str(p).strip()]
            for item in parsed_wikis:
                if wiki_run >= max(0, int(max_wiki)):
                    break
                q = str(item.get("query") or "").strip()
                who = str(item.get("who") or "").strip()
                lim = max(1, min(10, int(item.get("limit") or 5)))
                fp = f"wiki:{q.lower()}|{who.lower()}|{lim}"
                if fp in seen:
                    continue
                seen.add(fp)
                wiki_run += 1
                res = await asyncio.to_thread(
                    _user_memory.query_wiki_page,
                    q,
                    is_group=eff_is_group,
                    group_id=eff_gid,
                    user_id=eff_uid,
                    peer_uids=peer_list,
                    who=who,
                    limit=lim,
                    db_path=mem_db_path,
                    wrap_fence=False,
                    enabled_plugins=plugins_map,
                )
                raw_body = str((res or {}).get("body") or (res or {}).get("block") or "").strip()
                safe_body = _san.neutralize_untrusted_delimiters(raw_body)
                if safe_body:
                    sections.append(f"<data src=wiki>\n{safe_body}\n</data>")
                executed += 1
                if (res or {}).get("has_untrusted_group_data"):
                    _add_taint("wiki_untrusted_group_data")
                elif (res or {}).get("items"):
                    own_dm_scope = f"dm:{eff_uid}"
                    for it in (res or {}).get("items") or ():
                        if isinstance(it, dict):
                            sc = str(it.get("scope") or "").strip()
                            if sc and sc not in (own_dm_scope, "dm_private"):
                                _add_taint("wiki_public_memory")
                                break

    # ------------------------------------------------------------------
    # 3. [[QQ:history ...]] — Hard-bound current-chat history query
    # ------------------------------------------------------------------
    if bundle.history:
        parsed_hist = _chat_history.extract_history_directives("\n".join(bundle.history))
        if not history_perm_ok:
            sections.append("<data src=history>\n（当前无权查阅历史记录或历史查阅插件未启用）\n</data>")
        else:
            def _unwrap(ep: str, payload: Dict[str, Any], timeout: float = 4.0) -> Any:
                if napcat_tuple_call is None:
                    return None
                try:
                    tup = napcat_tuple_call(ep, payload, timeout=timeout)
                    if isinstance(tup, tuple) and len(tup) >= 2:
                        ok, data = tup[0], tup[1]
                        return data if ok else None
                    return tup
                except Exception:
                    return None

            hist_run = 0
            pending_img_urls: List[str] = []
            for qspec in parsed_hist:
                if hist_run >= max(0, int(max_history)):
                    break
                fp = f"history:{_chat_history.query_fingerprint(qspec)}"
                if fp in seen:
                    continue
                seen.add(fp)
                hist_run += 1
                res = await asyncio.to_thread(
                    _chat_history.run_query,
                    qspec,
                    is_group=eff_is_group,
                    group_id=eff_gid,
                    dm_user_id="" if eff_is_group else eff_uid,
                    bot_qq_id=str(bot_qq_id or ""),
                    napcat_fn=_unwrap,
                    db_path=runtime_db_path,
                    sessions_dir="",
                )
                summary = str((res or {}).get("summary") or "").strip()
                safe_summary = _san.neutralize_untrusted_delimiters(summary)
                if safe_summary:
                    sections.append(f"<data src=history>\n{safe_summary}\n</data>")
                executed += 1
                if int((res or {}).get("count") or 0) > 0 or safe_summary:
                    _add_taint("history_lookup")
                for u in (res or {}).get("image_urls") or ():
                    if u and len(pending_img_urls) < 4:
                        pending_img_urls.append(str(u))

            if pending_img_urls and vision_plugin_on and normalize_image_fn is not None:
                norm_imgs = await _normalize_history_images(
                    pending_img_urls,
                    normalize_image_fn=normalize_image_fn,
                    max_images=2,
                )
                if norm_imgs:
                    images.extend(norm_imgs)
                    _add_taint("history_lookup_image")

    return {
        "text": "\n\n".join(s for s in sections if s),
        "images": images,
        "has_taint": has_taint,
        "taint_reasons": taint_reasons,
        "executed": executed,
    }


def _truncate_clean(text: str, max_chars: int) -> str:
    s = str(text or "").strip()
    if len(s) <= max_chars:
        return s
    cut = s[: max(1, max_chars - 1)].rstrip()
    nl = cut.rfind("\n")
    if nl >= max_chars // 2:
        cut = cut[:nl].rstrip()
    return cut + "…"


def _build_mcp_napcat_call(napcat_http: Any) -> Optional[Callable[[str, Dict[str, Any], float], Any]]:
    """Build a ``get_msg``-only NapCat adapter so MCP lookups never block on history pagination."""
    if napcat_http is None:
        return None

    def _call(ep: str, payload: Dict[str, Any], timeout: float = 3.0) -> Any:
        if ep != "get_msg":
            return None
        try:
            if hasattr(napcat_http, "call_api"):
                resp = napcat_http.call_api(ep, payload or {}, timeout=timeout)
                if isinstance(resp, dict):
                    ok = str(resp.get("status") or "").lower() == "ok" or resp.get("retcode") == 0
                    return resp.get("data") if ok else None
                return None
            if callable(napcat_http):
                tup = napcat_http(ep, payload or {}, timeout=timeout)
                if isinstance(tup, tuple) and len(tup) >= 2:
                    return tup[1] if tup[0] else None
                return tup
        except Exception:
            return None
        return None

    return _call


def _normalize_history_images_sync(
    urls: Iterable[str],
    *,
    media_helper: Any,
    event_loop: Any = None,
    max_images: int = 2,
    timeout: float = 10.0,
) -> List[Dict[str, Any]]:
    """Synchronously download public history image URLs and normalize via ``media_helper`` (drop on failure)."""
    if media_helper is None or max_images <= 0:
        return []
    norm_fn = getattr(media_helper, "normalize_image", None)
    if norm_fn is None and callable(media_helper):
        norm_fn = media_helper
    if not callable(norm_fn):
        return []

    out: List[Dict[str, Any]] = []
    seen_urls: Set[str] = set()
    for raw_url in urls:
        if len(out) >= max_images:
            break
        u = str(raw_url or "").strip()
        if not u or u in seen_urls or not u.startswith(("http://", "https://")):
            continue
        seen_urls.add(u)
        try:
            raw, mime, _err = _http.download_public_bytes(
                u,
                timeout=8.0,
                max_bytes=12 * 1024 * 1024,
                allow_fake_ip_qq_media=True,
            )
        except Exception:
            continue
        if not raw:
            continue
        try:
            res = norm_fn(raw)
            if inspect.isawaitable(res):
                if event_loop is not None:
                    fut = asyncio.run_coroutine_threadsafe(res, event_loop)
                    try:
                        res = fut.result(timeout=timeout)
                    except Exception:
                        fut.cancel()
                        continue
                else:
                    try:
                        res = asyncio.run(asyncio.wait_for(res, timeout=timeout))
                    except Exception:
                        if hasattr(res, "close"):
                            try:
                                res.close()
                            except Exception:
                                pass
                        continue
            if isinstance(res, dict) and res.get("ok") and res.get("b64"):
                out.append({
                    "type": "image",
                    "data": str(res["b64"]),
                    "mimeType": str(res.get("mime") or mime or "image/jpeg"),
                })
        except Exception:
            # Fail-closed: NEVER fall back to raw base64
            continue
    return out


def _inspect_matched_history_images(
    *,
    chat_key: str,
    action: str,
    summary: str,
    explicit_msg_id: str,
    res_image_urls: Iterable[str],
    runtime_db_path: str,
    napcat_call: Optional[Callable[[str, Dict[str, Any], float], Any]] = None,
    is_group: bool = True,
    group_id: str = "",
    dm_user_id: str = "",
    bot_qq_id: str = "",
) -> Tuple[List[str], List[str]]:
    """Inspect matched history messages (strictly scoped to ``chat_key``) for image URLs and message IDs."""
    urls: List[str] = []
    seen_u: Set[str] = set()
    for u in res_image_urls or ():
        us = str(u or "").strip()
        if us and us not in seen_u and len(urls) < 4:
            seen_u.add(us)
            urls.append(us)

    img_mids: List[str] = []
    seen_m: Set[str] = set()
    exp_mid = str(explicit_msg_id or "").strip().lstrip("#")
    if urls and exp_mid:
        seen_m.add(exp_mid)
        img_mids.append(exp_mid)

    candidate_mids: List[str] = []
    if action in ("msg", "around") and exp_mid:
        candidate_mids = [exp_mid]
    else:
        seen_cand: Set[str] = set()
        if exp_mid:
            seen_cand.add(exp_mid)
            candidate_mids.append(exp_mid)
        for m in _SUMMARY_MSG_ID_RE.findall(str(summary or "")):
            ms = str(m or "").strip()
            if ms and ms not in seen_cand:
                seen_cand.add(ms)
                candidate_mids.append(ms)
                if len(candidate_mids) >= 30:
                    break

    if runtime_db_path and chat_key and candidate_mids:
        try:
            placeholders = ",".join("?" for _ in candidate_mids)
            with _rdb.read_conn(runtime_db_path) as conn:
                rows = conn.execute(
                    f"SELECT message_id, has_image, image_urls FROM messages "
                    f"WHERE chat_key = ? AND message_id IN ({placeholders})",
                    (chat_key, *candidate_mids),
                ).fetchall()
            row_map = {str(r["message_id"]): dict(r) for r in rows}
            for mid in candidate_mids:
                row = row_map.get(mid)
                if not row:
                    continue
                row_urls = _chat_history._extract_row_image_urls(row)
                row_has_img = bool(int(row.get("has_image") or 0)) or bool(row_urls)
                if not row_has_img:
                    continue
                if mid not in seen_m:
                    seen_m.add(mid)
                    img_mids.append(mid)
                for u in row_urls:
                    if u and u not in seen_u and len(urls) < 4:
                        seen_u.add(u)
                        urls.append(u)
                if (
                    not row_urls
                    and napcat_call is not None
                    and _chat_history._MSG_ID_RE.match(mid)
                    and len(urls) < 4
                ):
                    try:
                        raw_msg = napcat_call("get_msg", {"message_id": int(mid)}, 3.0)
                        if isinstance(raw_msg, dict) and _chat_history._verify_napcat_msg_ownership(
                            raw_msg, is_group, group_id, dm_user_id, bot_qq_id
                        ):
                            rec = _chat_history.onebot_msg_to_record(
                                raw_msg, chat_key=chat_key, bot_qq_id=bot_qq_id, source="napcat"
                            )
                            if rec:
                                for u in _chat_history._extract_row_image_urls(rec):
                                    if u and u not in seen_u and len(urls) < 4:
                                        seen_u.add(u)
                                        urls.append(u)
                    except Exception:
                        pass
        except Exception:
            pass

    return urls, img_mids


def _parse_mcp_lookup_args(
    arguments: Optional[Mapping[str, Any]],
    *,
    allow_images: bool = False,
) -> Dict[str, Any]:
    """Canonicalize raw MCP `qq_lookup` arguments and derive `(kind, fp, ...)` identically for core & lookup."""
    args: Dict[str, Any] = dict(arguments) if isinstance(arguments, Mapping) else {}
    raw_kind = str(args.get("kind") or args.get("domain") or "").strip().lower()
    if raw_kind in ("memory", "mem", "wiki", "memories"):
        kind = "memory"
    elif raw_kind in ("history", "chat", "messages", "log"):
        kind = "history"
    elif raw_kind in ("sticker", "meme", "stickers", "memes"):
        kind = "sticker"
    elif raw_kind in ("skill", "card", "skills"):
        kind = "skill"
    elif args.get("card_id"):
        kind = "skill"
    elif (
        args.get("around")
        or args.get("msg_id")
        or args.get("since")
        or args.get("before_id")
        or args.get("start")
        or args.get("end")
        or args.get("hours")
        or args.get("days")
        or args.get("order")
        or args.get("offset") is not None
        or args.get("window") is not None
        or args.get("context") is not None
    ):
        kind = "history"
    else:
        kind = "memory"

    query = str(args.get("query") or args.get("q") or "").strip()[:200]
    who = str(args.get("who") or args.get("sender") or "").strip()[:60]
    raw_lim = args.get("limit") if args.get("limit") is not None else args.get("n")
    if isinstance(raw_lim, bool):
        lim_val = 0
    else:
        try:
            lim_val = int(raw_lim) if raw_lim is not None else 0
        except (TypeError, ValueError):
            lim_val = 0

    fp = ""
    qspec: Optional[Dict[str, Any]] = None
    want_images = False
    target = ""
    if kind == "skill":
        target = str(args.get("card_id") or query or "").strip()
        if target:
            fp = f"mcp_skill:{target.lower()}"
    elif kind == "memory":
        lim = max(1, min(8, lim_val or 5))
        fp = f"mcp_mem:{query.lower()}|{who.lower()}|{lim}"
    elif kind == "history":
        raw_img_arg = args.get("images")
        if raw_img_arg is None or str(raw_img_arg).strip() == "":
            raw_img_arg = args.get("include_images")
        raw_want_images = str(raw_img_arg or "").strip().lower() in ("1", "true", "yes", "on")
        want_images = bool(allow_images and raw_want_images)
        hist_input: Dict[str, Any] = {}
        if query:
            hist_input["query"] = query
        if who:
            hist_input["sender"] = who
        for k_src in ("around", "msg_id", "since", "before_id", "start", "end", "hours", "days"):
            v_raw = args.get(k_src)
            if v_raw is not None and not isinstance(v_raw, bool):
                v_str = str(v_raw).strip()
                if v_str:
                    hist_input[k_src] = v_str
        for k_opt in ("offset", "window", "context", "ctx", "order"):
            v_raw = args.get(k_opt)
            if v_raw is not None and not isinstance(v_raw, bool):
                v_str = str(v_raw).strip()
                if v_str:
                    hist_input[k_opt] = v_str
        if want_images:
            hist_input["images"] = "1"
        hist_input["limit"] = max(1, min(25, lim_val or (15 if (query or who) else 20)))
        qspec = _chat_history.normalize_history_query(hist_input)
        qspec["limit"] = max(1, min(25, int(qspec.get("limit") or 15)))
        qspec["include_images"] = want_images
        fp = f"mcp_hist:{_chat_history.query_fingerprint(qspec)}|{1 if want_images else 0}"
    else:
        k_lim = max(1, min(5, lim_val or 5))
        fp = f"mcp_st:{query.lower()}|{k_lim}"

    return {
        "args": args,
        "kind": kind,
        "query": query,
        "who": who,
        "lim_val": lim_val,
        "want_images": want_images,
        "qspec": qspec,
        "target": target,
        "fp": fp,
    }


def compute_mcp_lookup_fingerprint(
    arguments: Optional[Mapping[str, Any]],
    *,
    allow_images: bool = False,
) -> Tuple[str, str]:
    """Return ``(kind, canonical_fingerprint)`` for pre-lock dedup & in-flight tracking."""
    parsed = _parse_mcp_lookup_args(arguments, allow_images=allow_images)
    return str(parsed["kind"]), str(parsed["fp"])


def format_mcp_duplicate_response(kind: str) -> Dict[str, Any]:
    """Return a canonical duplicate-query response dict for the given lookup `kind`."""
    if kind == "history":
        txt = "<data src=history>\n（重复查询：本轮已查过完全相同的历史条件，请换关键词、加 who=self / order=oldest / offset 或直接基于已有结果作答）\n</data>"
    elif kind == "sticker":
        txt = "<data src=stickers>\n（重复查询：本轮已查过完全相同的表情包条件，请换关键词或直接从已有候选中选择）\n</data>"
    elif kind == "skill":
        txt = "（重复查询：本轮已加载过相同的技能卡，请直接参考已有语法作答）"
    else:
        txt = "<data src=wiki>\n（重复查询：本轮已查过完全相同的长期记忆条件，请换关键词或直接基于已有上下文作答）\n</data>"
    return {
        "text": txt,
        "images": [],
        "has_taint": False,
        "taint_reasons": [],
        "is_error": False,
        "matched_count": 0,
        "duplicate": True,
    }


def execute_mcp_qq_lookup(
    arguments: Optional[Mapping[str, Any]],
    *,
    chat_key: str,
    is_group: bool,
    group_id: str,
    user_id: str,
    actor_role: str,
    is_global_admin: bool,
    is_admin_dm: bool = False,
    bot_qq_id: str = "",
    peer_uids: Iterable[str] = (),
    allowed_caps: Optional[Set[str]] = None,
    enabled_plugins: Optional[Mapping[str, bool]] = None,
    plugin_settings: Optional[Mapping[str, Any]] = None,
    runtime_db_path: str = "",
    mem_db_path: str = "",
    seen_queries: Optional[Set[str]] = None,
    loaded_skills: Optional[Set[str]] = None,
    allow_images: bool = False,
    napcat_http: Any = None,
    media_helper: Any = None,
    event_loop: Any = None,
    mcp_supports_image_content: bool = True,
) -> Dict[str, Any]:
    """Synchronous scoped read-only executor for ``hakimi_ro/qq_lookup`` MCP tool calls.

    Strictly binds every query to ``chat_key`` (ignoring any model-supplied chat/group/user IDs),
    enforces ``bot_permissions`` + ``enabled_plugins`` + ``plugin_settings``, runs purely against
    local SQLite / sticker index (<5ms, zero NapCat HTTP pagination blocking), optionally downloads
    & normalizes up to 2 history images on direct turns (Section 4.5), never leaks ``source_chat`` /
    ``source_user`` / ``file``, and reports accurate taint reasons for Admin DM ``MEM-C3``.
    """
    from hakimi.infra import plugins as _plugins
    import sticker_library as _sticker_lib

    bound_ck, eff_is_group, eff_gid, eff_uid = _bind_chat_scope(chat_key, is_group, group_id, user_id)
    if not bound_ck:
        return {
            "text": "（会话上下文无效，无法执行查询）",
            "images": [],
            "has_taint": False,
            "taint_reasons": [],
            "is_error": True,
            "matched_count": 0,
            "duplicate": False,
        }

    plugins_map: Dict[str, bool] = (
        {str(k): bool(v) for k, v in enabled_plugins.items()}
        if enabled_plugins is not None
        else dict(_plugins.builtin_flags_snapshot())
    )
    settings_map: Dict[str, Any] = (
        dict(plugin_settings)
        if plugin_settings is not None
        else dict(_plugins.builtin_settings_snapshot())
    )
    policy = _perm.load_policy_snapshot()
    perm_gid = eff_gid if eff_is_group else None
    perm_is_dm = not eff_is_group

    if allowed_caps is None:
        base_caps = _skill_cards.compute_allowed_caps(
            actor_role=actor_role,
            group_id=perm_gid,
            is_dm=perm_is_dm,
            policy=policy,
            is_global_admin=is_global_admin,
            enabled_plugins=plugins_map,
        )
    else:
        base_caps = set(allowed_caps)

    eff_allowed_caps: Set[str] = {
        cap
        for cap in base_caps
        if _perm.is_allowed(
            cap,
            actor_role=actor_role,
            group_id=perm_gid,
            is_dm=perm_is_dm,
            policy=policy,
            is_global_admin=is_global_admin,
        )
    }

    parsed = _parse_mcp_lookup_args(arguments, allow_images=allow_images)
    args = parsed["args"]
    kind = parsed["kind"]
    query = parsed["query"]
    who = parsed["who"]
    lim_val = parsed["lim_val"]
    fp = parsed["fp"]

    taint_reasons: List[str] = []
    has_taint = False
    seen = seen_queries if seen_queries is not None else set()
    loaded = loaded_skills if loaded_skills is not None else set()

    def _add_taint(reason: str) -> None:
        nonlocal has_taint
        has_taint = True
        if reason and reason not in taint_reasons:
            taint_reasons.append(reason)

    web_tip = (
        f"\n（{WEB_SEARCH_TIP}）"
        if "web_search" in eff_allowed_caps and _plugin_flag(plugins_map, "web_search", default=True)
        else ""
    )

    # 1. Trusted skill card lookup (permission-filtered, max 600 chars)
    if kind == "skill":
        target = parsed["target"]
        if not target:
            body = _skill_cards.render_directory(eff_allowed_caps, enabled_plugins=plugins_map)
            return {
                "text": _truncate_clean(body or "（当前无可用技能卡）", 600),
                "images": [],
                "has_taint": False,
                "taint_reasons": [],
                "is_error": False,
                "matched_count": 1 if body else 0,
                "duplicate": False,
            }
        if fp and fp in seen:
            return format_mcp_duplicate_response("skill")
        loaded_pairs, denied_ids = _skill_cards.load_cards(
            [target],
            eff_allowed_caps,
            enabled_plugins=plugins_map,
        )
        if fp and (loaded_pairs or not denied_ids):
            seen.add(fp)
        out_parts: List[str] = []
        for cid, cbody in loaded_pairs:
            loaded.add(cid)
            out_parts.append(cbody)
        if denied_ids:
            safe_den = [_san.neutralize_untrusted_delimiters(str(d)) for d in denied_ids if str(d or "").strip()]
            if safe_den:
                out_parts.append(f"[技能卡未授权或未启用: {', '.join(safe_den)}]")
        return {
            "text": _truncate_clean("\n\n".join(out_parts) or "（未找到匹配技能卡）", 600),
            "images": [],
            "has_taint": False,
            "taint_reasons": [],
            "is_error": False,
            "matched_count": len(loaded_pairs),
            "duplicate": False,
            "no_refund": bool(denied_ids and not loaded_pairs),
        }

    # 2. Scoped long-term memory & Admin DM cross-group recap lookup (max 900 chars)
    if kind == "memory":
        if not _plugin_flag(plugins_map, "memory_recall", default=True):
            return {
                "text": "<data src=wiki>\n（长期记忆查阅已关闭）\n</data>",
                "images": [],
                "has_taint": False,
                "taint_reasons": [],
                "is_error": False,
                "matched_count": 0,
                "duplicate": False,
                "no_refund": True,
            }
        lim = max(1, min(8, lim_val or 5))
        if fp in seen:
            return format_mcp_duplicate_response("memory")
        seen.add(fp)
        peer_list = [str(p).strip() for p in (peer_uids or ()) if str(p).strip()]
        admin_cross = bool(is_admin_dm and is_global_admin and (not eff_is_group))
        res = _user_memory.query_wiki_page(
            query,
            is_group=eff_is_group,
            group_id=eff_gid,
            user_id=eff_uid,
            peer_uids=peer_list,
            who=who,
            limit=lim,
            db_path=mem_db_path,
            wrap_fence=False,
            enabled_plugins=plugins_map,
            plugin_settings=settings_map,
            allow_admin_cross_group=admin_cross,
        )
        own_dm_scope = f"dm:{eff_uid}"
        if (res or {}).get("has_untrusted_group_data"):
            _add_taint("admin_cross_group_memory" if admin_cross else "wiki_untrusted_group_data")
        for it in (res or {}).get("items") or ():
            if isinstance(it, dict):
                sc = str(it.get("scope") or "").strip()
                if sc and sc not in (own_dm_scope, "dm_private"):
                    _add_taint("admin_cross_group_memory" if admin_cross else "wiki_public_memory")
                    break

        body_parts: List[str] = []
        wiki_items = list((res or {}).get("items") or [])
        wiki_body = str((res or {}).get("body") or (res or {}).get("block") or "").strip()
        if wiki_items and wiki_body:
            body_parts.append(wiki_body)

        adm_matched = 0
        # In Admin DM, also support cross-group daily briefing / fallback recall (still blocking other users' private DMs!)
        if admin_cross:
            adm_q = (f"{who} {query}".strip() if (who and who not in query) else (query or who)).strip()
            if adm_q:
                adm_res = _user_memory.build_prompt_memory_blocks(
                    sender_id=eff_uid,
                    sender_name="管理员",
                    query=adm_q,
                    is_group=False,
                    group_id="",
                    admin_ids={eff_uid},
                    is_first_turn=False,
                    db_path=mem_db_path,
                    record_trace=False,
                    apply_session_dedup=False,
                    is_admin=True,
                    current_user_text=adm_q,
                    prompt_mode="v4",
                    enabled_plugins=plugins_map,
                    plugin_settings=settings_map,
                )
                if isinstance(adm_res, dict):
                    adm_brief = str(adm_res.get("briefing_block") or "").strip()
                    adm_blk = str(adm_res.get("memory_block") or "").strip()
                    if adm_brief and adm_brief not in body_parts:
                        body_parts.append(adm_brief)
                        _add_taint("admin_group_briefing")
                    elif (not wiki_items) and adm_blk and adm_blk not in body_parts:
                        body_parts.append(adm_blk)
                    adm_sel = list(adm_res.get("selected") or [])
                    if adm_brief or (not wiki_items):
                        adm_matched = len(adm_sel) or (1 if (adm_brief or adm_blk) else 0)
                    if adm_res.get("has_untrusted_group_data"):
                        _add_taint("admin_cross_group_memory")
                    for tr in adm_res.get("taint_reasons") or ():
                        trs = str(tr or "").strip()
                        if trs:
                            _add_taint(trs)
                    for it in adm_sel:
                        if isinstance(it, dict):
                            sc = str(it.get("scope") or "").strip()
                            if sc and sc not in (own_dm_scope, "dm_private"):
                                _add_taint("admin_cross_group_memory")
                                break

        if not body_parts and wiki_body:
            body_parts.append(wiki_body)
        merged = "\n\n".join(p for p in body_parts if p).strip() or "（未找到相关长期记忆）"
        safe_body = _truncate_clean(_san.neutralize_untrusted_delimiters(merged), 1100)
        return {
            "text": f"<data src=wiki>\n{safe_body}\n</data>" + ("" if wiki_items or adm_matched else web_tip),
            "images": [],
            "has_taint": has_taint,
            "taint_reasons": taint_reasons,
            "is_error": False,
            "matched_count": len(wiki_items) + adm_matched,
            "duplicate": False,
        }

    # 3. Hard-bound current-chat SQLite history lookup (CHAT_HISTORY_MCP_MAX_CHARS, default 1600; optional images)
    if kind == "history":
        history_plugin_on = _plugin_flag(plugins_map, "history_lookup", "chat_history_lookup", default=True)
        history_perm_ok = (
            history_plugin_on
            and ("chat_history_lookup" in eff_allowed_caps)
            and _perm.is_allowed(
                "chat_history_lookup",
                actor_role=actor_role,
                group_id=perm_gid,
                is_dm=perm_is_dm,
                policy=policy,
                is_global_admin=is_global_admin,
            )
        )
        if not history_perm_ok:
            return {
                "text": "<data src=history>\n（当前无权查阅历史记录或历史查阅插件未启用）\n</data>",
                "images": [],
                "has_taint": False,
                "taint_reasons": [],
                "is_error": False,
                "matched_count": 0,
                "duplicate": False,
                "no_refund": True,
            }
        want_images = bool(parsed["want_images"])
        qspec = dict(parsed["qspec"] or {})
        if fp in seen:
            return format_mcp_duplicate_response("history")
        seen.add(fp)

        mcp_napcat_call = _build_mcp_napcat_call(napcat_http)
        hist_max_chars = _chat_history.get_mcp_result_max_chars()
        res = _chat_history.run_query(
            qspec,
            is_group=eff_is_group,
            group_id=eff_gid,
            dm_user_id="" if eff_is_group else eff_uid,
            bot_qq_id=str(bot_qq_id or ""),
            napcat_fn=mcp_napcat_call or (lambda *_a, **_kw: None),
            db_path=runtime_db_path,
            sessions_dir="",
            max_chars=hist_max_chars,
        )
        summary = str((res or {}).get("summary") or "").strip() or "（未找到匹配的历史记录）"
        safe_summary = _truncate_clean(_san.neutralize_untrusted_delimiters(summary), hist_max_chars)
        matched_count = int((res or {}).get("count") or 0)
        if matched_count > 0:
            _add_taint("history_lookup")

        image_blocks: List[Dict[str, Any]] = []
        hint_line = ""
        vision_plugin_on = _plugin_flag(plugins_map, "multimodal_vision", default=True)
        res_img_urls = list((res or {}).get("image_urls") or [])
        if allow_images and vision_plugin_on and (matched_count > 0 or bool(res_img_urls)):
            cand_urls, img_mids = _inspect_matched_history_images(
                chat_key=bound_ck,
                action=str(qspec.get("action") or ""),
                summary=summary,
                explicit_msg_id=str(qspec.get("msg_id") or ""),
                res_image_urls=res_img_urls,
                runtime_db_path=runtime_db_path,
                napcat_call=mcp_napcat_call if want_images else None,
                is_group=eff_is_group,
                group_id=eff_gid,
                dm_user_id="" if eff_is_group else eff_uid,
                bot_qq_id=str(bot_qq_id or ""),
            )
            if cand_urls or img_mids:
                primary_raw_mid = img_mids[0] if img_mids else str(qspec.get("msg_id") or "")
                safe_mid = _SAFE_MID_RE.sub("", primary_raw_mid)[:40]
                lookup_cmd = (
                    f"<lookup>[[QQ:history msg_id={safe_mid} images=1]]</lookup>"
                    if safe_mid
                    else "<lookup>[[QQ:history images=1]]</lookup>"
                )
                if want_images and mcp_supports_image_content and media_helper is not None:
                    if cand_urls:
                        image_blocks = _normalize_history_images_sync(
                            cand_urls,
                            media_helper=media_helper,
                            event_loop=event_loop,
                            max_images=2,
                            timeout=10.0,
                        )
                    if image_blocks:
                        _add_taint("history_lookup_image")
                    else:
                        hint_line = f"（该条含图片，暂未能直接加载图片，要看图请输出 {lookup_cmd}）"
                elif want_images and (not mcp_supports_image_content or media_helper is None):
                    hint_line = f"（该条含图片，当前工具通道不支持直接传图，要看图请输出 {lookup_cmd}）"
                elif not want_images:
                    hint_line = f"（以上记录含图片，如需看图可加 images=1 参数或用 {lookup_cmd}）"

        out_text = f"<data src=history>\n{safe_summary}\n</data>"
        if hint_line:
            out_text = f"{out_text}\n{hint_line}"
        # A single hit is usually the question that was just asked.
        if qspec.get("query") and matched_count <= 1:
            out_text += web_tip
        no_refund = (not bool((res or {}).get("ok"))) or bool((res or {}).get("out_of_range"))
        return {
            "text": out_text,
            "images": image_blocks,
            "has_taint": has_taint,
            "taint_reasons": taint_reasons,
            "is_error": False,
            "matched_count": matched_count,
            "duplicate": False,
            "no_refund": no_refund,
        }

    # 4. Read-only sticker search (max 320 chars; NEVER exposes source_chat / source_user / file!)
    sticker_plugin_on = _plugin_flag(plugins_map, "sticker_library", default=True)
    if not (sticker_plugin_on and ("send_sticker_library" in eff_allowed_caps)):
        return {
            "text": "<data src=stickers>\n（当前无权发送表情包或表情包插件未启用）\n</data>",
            "images": [],
            "has_taint": False,
            "taint_reasons": [],
            "is_error": False,
            "matched_count": 0,
            "duplicate": False,
            "no_refund": True,
        }
    k_lim = max(1, min(5, lim_val or 5))
    if fp in seen:
        return format_mcp_duplicate_response("sticker")
    seen.add(fp)
    st_cfg = dict(settings_map.get("sticker_library") or {})
    exclude_chat = bool(is_admin_dm and not bool(st_cfg.get("admin_include_chat_stickers", True)))
    items = _sticker_lib.search_top_k(
        query,
        k=k_lim,
        exclude_chat=exclude_chat,
        fallback_if_empty=True,
        sync_backfill=False,
    )
    st_lines: List[str] = ["[表情包候选（用 [[QQ:meme id=编号]] 发送）]"]
    st_matched = 0
    for it in items[:k_lim]:
        if not isinstance(it, dict):
            continue
        sid_num = int(it.get("id") or 0)
        if sid_num <= 0:
            continue
        st_matched += 1
        if str(it.get("source") or "").strip() == "chat":
            _add_taint("sticker_chat_metadata")
        nm = _san.sanitize_untrusted_text(str(it.get("name") or ""), single_line=True, max_len=16)
        raw_tags = it.get("tags")
        tag_str = "/".join(str(t) for t in raw_tags[:4] if t) if isinstance(raw_tags, list) else str(raw_tags or "")
        safe_tags = _san.sanitize_untrusted_text(tag_str, single_line=True, max_len=28)
        usage = _san.sanitize_untrusted_text(str(it.get("usage") or ""), single_line=True, max_len=32)
        seg = "｜".join(p for p in (nm, safe_tags, usage) if p)
        st_lines.append(f"- #{sid_num} {seg}".rstrip())
    if len(st_lines) == 1:
        st_lines.append("（暂无匹配表情包）")
    safe_st = _truncate_clean(_san.neutralize_untrusted_delimiters("\n".join(st_lines)), 320)
    return {
        "text": f"<data src=stickers>\n{safe_st}\n</data>",
        "images": [],
        "has_taint": has_taint,
        "taint_reasons": taint_reasons,
        "is_error": False,
        "matched_count": st_matched,
        "duplicate": False,
    }
