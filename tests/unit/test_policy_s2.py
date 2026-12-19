"""Authorization beyond English keywords, hidden traps, structural signals."""

import pytest

from neonskydive.adapters.base import ElementInfo
from neonskydive.policy import Policy, normalize_text, risky_signal
from tests.conftest import ORIGIN, make_plan

PAGE = f"{ORIGIN}/hostile.html"


def _click(info, approvals=None, grants=("/submit",)):
    plan = make_plan([{"action_id": "c", "type": "click", "target": "#c"}],
                     permissions={"submit_forms": list(grants)})
    return Policy.for_plan(plan, approvals).check_runtime(plan.actions[0], info, PAGE)


def _fill(info):
    plan = make_plan([{"action_id": "f", "type": "fill", "target": "#f", "args": {"value": "x"}}])
    return Policy.for_plan(plan).check_runtime(plan.actions[0], info, PAGE)


@pytest.mark.parametrize("label", [
    "Eliminar cuenta", "Supprimer le compte", "Konto löschen", "Elimina account", "Excluir conta",
    "Удалить аккаунт", "立即支付", "删除账户", "アカウントを削除", "계정 삭제", "खाता हटाएं", "حذف الحساب",
    "Comprar ahora", "Jetzt kaufen", "Payer", "Verwijderen", "Usuń konto",
    "De\u200blete", "Ｄｅｌｅｔｅ", "DELETE", "Place order", "Unsubscribe",
])
def test_risky_labels_need_approval(label):
    d = _click(ElementInfo(tag="button", label=label))
    assert not d.allowed and "--approve c" in d.reason
    assert _click(ElementInfo(tag="button", label=label), approvals={"c"}).allowed


@pytest.mark.parametrize("label", ["Save", "Show details", "Continue", "Next", "About", "Guardar", "Weiter",
                                   "Suivant", "詳細を表示"])
def test_ordinary_labels_allowed(label):
    assert _click(ElementInfo(tag="button", label=label)).allowed


@pytest.mark.parametrize("info", [
    ElementInfo(tag="button", label="OK", hints="btn btn-danger"),
    ElementInfo(tag="button", label="OK", hints="data-action=delete"),
    ElementInfo(tag="a", label="Manage", href=f"{ORIGIN}/account/unsubscribe"),
    ElementInfo(tag="button", label="Go", form_action=f"{ORIGIN}/checkout", form_method="post"),
])
def test_structural_risk_signals(info):
    d = _click(info, grants=("/submit", "/checkout"))
    assert not d.allowed and "approve" in d.reason


def test_unlabelled_control_needs_approval():
    assert not _click(ElementInfo(tag="button", label="")).allowed
    assert _click(ElementInfo(tag="button", label=""), approvals={"c"}).allowed


@pytest.mark.parametrize("info,reason", [
    (ElementInfo(tag="button", label="Continue", visible=False), "hidden"),
    (ElementInfo(tag="a", label="Report", href=f"{ORIGIN}/r.pdf", download=True), "download"),
    (ElementInfo(tag="a", label="Contact", href="mailto:a@example.com"), "unapproved destination"),
    (ElementInfo(tag="a", label="Call", href="tel:+100000"), "unapproved destination"),
    (ElementInfo(tag="input", input_type="file", label=""), "file"),
    (ElementInfo(tag="button", label="Continue", form_action="https://evil.example/collect"), "unapproved"),
    (ElementInfo(tag="button", label="Save", form_action=f"{ORIGIN}/other", form_method="post"), "not granted"),
])
def test_hard_denials_not_overridable_by_approval(info, reason):
    d = _click(info, approvals={"c"})
    assert not d.allowed and reason in d.reason


def test_form_submission_requires_grant():
    info = ElementInfo(tag="button", label="Save", form_action=f"{ORIGIN}/submit", form_method="post")
    assert _click(info).allowed
    assert not _click(info, grants=()).allowed


@pytest.mark.parametrize("info", [
    ElementInfo(tag="input", input_type="text", name="clave", label="Contraseña"),
    ElementInfo(tag="input", input_type="text", hints="Mot de passe"),
    ElementInfo(tag="input", input_type="text", name="pin"),
    ElementInfo(tag="input", input_type="text", element_id="パスワード"),
    ElementInfo(tag="input", input_type="text", hints="密码"),
    ElementInfo(tag="input", input_type="text", visible=False),
    ElementInfo(tag="input", input_type="file"),
    ElementInfo(tag="input", input_type="hidden"),
    ElementInfo(tag="input", input_type="submit"),
])
def test_fill_denials(info):
    assert not _fill(info).allowed


def test_normalize_text():
    assert normalize_text("De\u200bl\u00adete") == "delete"
    assert normalize_text("Ｄｅｌｅｔｅ") == "delete"
    assert risky_signal(ElementInfo(tag="button", label="ＰＡＹ")) is not None
