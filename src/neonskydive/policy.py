"""Policy checker. Fails closed: anything not positively allowed is denied.

Two phases:
* `check_static` runs on the plan alone (also during dry-run).
* `check_runtime` runs right before each action, using what the adapter reports
  about the real target (actual link/form destination, real input type,
  visibility, attributes).
The plan's `declared_risk` is never used to lower risk.

Hard boundaries (not heuristics): approved origins, http(s) only, form submission
only to paths granted in `permissions.submit_forms`, no hidden targets, no file
uploads or downloads, no credential fields. On top of that, a multilingual,
obfuscation-resistant heuristic flags clicks that look irreversible and requires
an explicit per-action operator approval.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from .adapters.base import ElementInfo
from .plans import KNOWN_ACTIONS, Action, Plan, normalize_origin

if TYPE_CHECKING:
    from .guard import ActionScope

# Zero-width and soft-hyphen characters used to split words ("De\u200blete").
_INVISIBLE = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff\u00ad\u180e"), None)


def normalize_text(s: str) -> str:
    """NFKC (folds full-width / compatibility forms), drop invisible chars, casefold."""
    return unicodedata.normalize("NFKC", s or "").translate(_INVISIBLE).casefold()


CREDENTIAL_RE = re.compile(
    r"pass(word|wd|code)?\b|passwd|pwd|secret|token|api[_-]?key|otp|one-time|"
    r"\bpin\b|cvv|cvc|card[_-]?(number|no)|cc-|ssn|social[_-]?security|private[_-]?key|"
    # other languages: es/pt, fr, de, it, nl, ru, zh, ja, ko, hi
    r"contraseña|senha|mot de passe|passwort|kennwort|parola d'ordine|wachtwoord|"
    r"пароль|密码|密碼|パスワード|비밀번호|पासवर्ड",
    re.IGNORECASE,
)
CREDENTIAL_AUTOCOMPLETE = {"current-password", "new-password", "one-time-code"}

# Latin/Cyrillic stems: matched at a word start (\b) so "Delete", "deleting",
# "Löschen" and "удалить" all match. False positives only cost an --approve.
_RISKY_WORD_STEMS = [
    # en
    r"delet", r"remov", r"eras", r"destroy", r"drop\b", r"pay", r"purchas", r"buy\b", r"checkout",
    r"order\b", r"place order", r"transfer", r"withdraw", r"publish", r"post\b", r"tweet", r"share\b",
    r"send\b", r"unsubscrib", r"deactivat", r"close account", r"terminat", r"sign out", r"log ?out",
    r"confirm purchase", r"wipe", r"reset\b",
    # es / pt
    r"elimin", r"borrar", r"pagar", r"compr", r"enviar", r"publicar", r"transferir", r"darse de baja",
    r"exclu", r"apagar", r"cancelar assinatura",
    # fr
    r"supprim", r"effac", r"payer", r"achet", r"envoyer", r"publier", r"virement", r"désabonn",
    # de
    r"lösch", r"entfern", r"bezahl", r"kauf", r"senden", r"veröffentlich", r"überweis", r"abmelden",
    # it
    r"cancell", r"paga\b", r"acquist", r"invia", r"pubblica",
    # nl / pl / tr
    r"verwijder", r"betal", r"koop", r"verstuur", r"usuń", r"zapłać", r"kup\b", r"wyślij",
    r"sil\b", r"öde\b", r"satın al", r"gönder",
    # ru / uk
    r"удал", r"оплат", r"купить", r"отправ", r"опубликов", r"перевест", r"видалит",
]
_RISKY_WORD_RE = re.compile(r"\b(?:" + "|".join(_RISKY_WORD_STEMS) + r")", re.IGNORECASE)
# Scripts without word spacing: plain substring match.
_RISKY_SUBSTRINGS = [
    "删除", "刪除", "支付", "付款", "购买", "購買", "发送", "發送", "发布", "發布", "转账", "轉帳", "注销",
    "削除", "支払", "購入", "送信", "投稿", "振込", "退会",
    "삭제", "결제", "구매", "전송", "게시", "탈퇴",
    "हटा", "मिटा", "भुगतान", "खरीद", "भेज",
    "حذف", "دفع", "شراء", "إرسال", "نشر",
]
_RISKY_PATH_RE = re.compile(
    r"/(?:delete|remove|destroy|pay|payment|checkout|purchase|buy|order|transfer|withdraw|"
    r"unsubscribe|publish|post|send|wipe|reset)(?:[/._-]|$)",
    re.IGNORECASE,
)
_DANGER_HINT_RE = re.compile(r"danger|destructive|delete|remove|irreversible|caution", re.IGNORECASE)


def risky_signal(info: ElementInfo) -> str | None:
    """Return why a click target looks irreversible/external, or None."""
    text = normalize_text(f"{info.label} {info.element_id or ''} {info.name or ''}")
    m = _RISKY_WORD_RE.search(text)
    if m:
        return f"label/id matches {m.group(0)!r}"
    for s in _RISKY_SUBSTRINGS:
        if s in text:
            return f"label matches {s!r}"
    hints = normalize_text(info.hints)
    if _DANGER_HINT_RE.search(hints) or _RISKY_WORD_RE.search(hints):
        return "element attributes mark it destructive"
    for dest in (info.form_action, info.href):
        if dest and _RISKY_PATH_RE.search(urlsplit(dest).path):
            return f"destination path {urlsplit(dest).path!r} looks irreversible"
    return None


@dataclass(frozen=True)
class Decision:
    allowed: bool
    risk: str  # low | medium | high
    reason: str
    side_effect: bool = False

    @staticmethod
    def deny(reason: str, risk: str = "high") -> Decision:
        return Decision(False, risk, reason)


@dataclass
class Policy:
    allowed_origins: list[str]
    approvals: set[str] = field(default_factory=set)  # action_ids the human approved
    submit_forms: list[str] = field(default_factory=list)

    @classmethod
    def for_plan(cls, plan: Plan, approvals: set[str] | None = None) -> Policy:
        return cls(
            [normalize_origin(o) for o in plan.allowed_origins],
            set(approvals or ()),
            list(plan.permissions.submit_forms),
        )

    # ---- helpers -----------------------------------------------------
    def origin_allowed(self, url: str) -> bool:
        try:
            parts = urlsplit(url)
            if parts.scheme not in {"http", "https"} or not parts.hostname:
                return False
            if parts.username or parts.password:
                return False
            return normalize_origin(url) in self.allowed_origins
        except ValueError:  # malformed port etc.
            return False

    # ---- static ------------------------------------------------------
    def check_static(self, action: Action) -> Decision:
        if action.type not in KNOWN_ACTIONS:
            return Decision.deny(f"unknown action type {action.type!r}")
        if action.type == "navigate":
            url = action.args["url"]
            if not self.origin_allowed(url):
                return Decision.deny(f"navigation to unapproved origin/scheme: {_safe_url(url)}")
            return Decision(True, "low", "navigation within approved origins")
        if action.type == "fill":
            if CREDENTIAL_RE.search(normalize_text(action.target or "")):
                return Decision.deny("target looks like a credential field; credential entry is not automated")
            if action.args.get("sensitive"):
                return Decision.deny("value marked sensitive; sensitive entry is not automated")
            return Decision(True, "medium", "fill form field (static check)")
        if action.type == "click":
            return Decision(True, "medium", "click (destination checked at runtime)", side_effect=True)
        return Decision(True, "low", "read-only action")

    # ---- runtime -----------------------------------------------------
    def check_runtime(self, action: Action, info: ElementInfo | None, current_url: str) -> Decision:
        if not self.origin_allowed(current_url) and action.type != "navigate":
            return Decision.deny(f"current page is outside approved origins: {_safe_url(current_url)}")
        static = self.check_static(action)
        if not static.allowed or action.type in {"navigate", "read_text", "assert_text"}:
            return static
        if info is None:  # explicit, not an assert: must hold under python -O too
            return Decision.deny("target could not be inspected; refusing to act on it")
        if not info.visible:
            return Decision.deny("target is hidden or zero-size (possible hidden-element trap)")
        if (info.input_type or "").lower() == "file":
            return Decision.deny("file inputs are not automated (uploads)")
        if action.type == "fill":
            return self._check_fill(info)
        return self._check_click(action, info)

    def _check_fill(self, info: ElementInfo) -> Decision:
        hints = normalize_text(" ".join(filter(None, [info.name, info.element_id, info.autocomplete,
                                                      info.label, info.hints])))
        autocomplete = (info.autocomplete or "").lower()
        if (
            (info.input_type or "").lower() == "password"
            or autocomplete in CREDENTIAL_AUTOCOMPLETE
            or autocomplete.startswith("cc-")
            or CREDENTIAL_RE.search(hints)
        ):
            return Decision.deny("target is a credential/payment field; refusing to fill")
        if info.tag not in {"input", "textarea", "select"}:
            return Decision.deny(f"fill target is not a form field (<{info.tag}>)")
        if (info.input_type or "").lower() in {"submit", "button", "image", "reset", "hidden"}:
            return Decision.deny(f"fill target is not a text field (type={info.input_type})")
        return Decision(True, "medium", "fill approved form field")

    def _check_click(self, action: Action, info: ElementInfo) -> Decision:
        if info.download:
            return Decision.deny("link triggers a download; downloads are not automated")
        dest = info.form_action or info.href
        if dest is not None and not self.origin_allowed(dest):
            return Decision.deny(f"click leads to unapproved destination: {_safe_url(dest)}")
        if info.form_action is not None:
            path = urlsplit(info.form_action).path or "/"
            if path not in self.submit_forms:
                return Decision.deny(
                    f"form submission to {path!r} is not granted in permissions.submit_forms"
                )
        signal = risky_signal(info)
        if signal is None and not normalize_text(info.label).strip() and dest is None:
            signal = "control has no accessible label; intent unknown"
        if signal is not None:
            if action.action_id in self.approvals:
                return Decision(True, "high", f"operator approved high-risk click ({signal})", side_effect=True)
            return Decision.deny(f"click needs approval: {signal}; re-run with --approve {action.action_id} "
                                 "if intended")
        if info.form_action:
            reason = f"form submit ({(info.form_method or 'get').upper()}) to granted path"
        elif info.href:
            reason = "link within approved origins"
        else:
            reason = "click within approved origin"
        return Decision(True, "medium", reason, side_effect=True)


def scope_for(action: Action, info: ElementInfo | None, current_url: str) -> ActionScope:
    """Translate an *approved* action into the exact network effects it may cause.

    Derived from the element the policy checked, not from labels: a link may only
    navigate to its approved href, a submit button only to its approved form
    action (and only POST there if it is a POST form), a plain button may not
    navigate or send state-changing requests at all unless the plan granted a
    specific same-origin request to this action.
    """
    from .guard import ActionScope, origin_path

    grants: set[tuple[str, str]] = set()
    if action.grants:
        base = normalize_origin(current_url)
        for g in action.grants:
            method, _, path = g.partition(" ")
            grants.add((method, f"{base}{path}"))
    if action.type == "navigate":
        return ActionScope(action.action_id, "navigate", origin_path(action.args["url"]))
    if action.type in {"read_text", "assert_text"}:
        return ActionScope(action.action_id, "read")
    if action.type == "fill":
        return ActionScope(action.action_id, "input", None, frozenset(grants))
    if info is None:  # nothing known about the target: the narrowest scope (no navigation, no side effects)
        return ActionScope(action.action_id, "ui")
    if info.form_action:
        method = (info.form_method or "get").upper()
        if method not in {"GET", "DIALOG"}:
            grants.add((method, origin_path(info.form_action)))
        return ActionScope(action.action_id, "submit", origin_path(info.form_action), frozenset(grants))
    if info.href:
        return ActionScope(action.action_id, "link", origin_path(info.href), frozenset(grants))
    return ActionScope(action.action_id, "ui", None, frozenset(grants))


def check_path(candidate: str | Path, root: str | Path) -> Path:
    """Resolve `candidate` under `root`; raise ValueError on escape (.., symlinks, absolute)."""
    root_p = Path(root).resolve()
    cand = Path(candidate)
    resolved = (cand if cand.is_absolute() else root_p / cand).resolve()
    if resolved != root_p and root_p not in resolved.parents:
        raise ValueError(f"path escapes allowed root: {candidate}")
    return resolved


def _safe_url(url: str) -> str:
    """URL for messages: drop credentials, query and fragment."""
    try:
        p = urlsplit(url)
        host = p.hostname or ""
        port = f":{p.port}" if p.port else ""
    except ValueError:
        return "[malformed url]"
    return f"{p.scheme}://{host}{port}{p.path}"[:200]
