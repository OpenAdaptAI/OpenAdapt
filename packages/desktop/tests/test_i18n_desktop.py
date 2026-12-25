"""Unit tests for OpenAdapt Desktop Python i18n, locale settings, dispatch, and portal."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from openadapt_desktop import i18n, locale_settings
from openadapt_desktop.config import EngineConfig
from openadapt_desktop.dispatch import EngineDispatcher, EngineServices
from openadapt_desktop.portal.ingress import resolve_ingress
from openadapt_desktop.portal.notifications import (
    ALLOWED_NOTIFICATION_LOCALES,
    NOTIFICATION_FIELDS,
    NotificationLeak,
    assert_generic_notification,
    build_notification,
    notification_from_upstream,
)
from openadapt_desktop.portal.pairing import DevicePairingStore
from openadapt_desktop.portal.server import PortalApp


@pytest.fixture(autouse=True)
def _isolate_locale_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Keep every test isolated from the host machine's ~/.openadapt/ and env."""
    monkeypatch.delenv("OPENADAPT_LANG", raising=False)
    monkeypatch.setenv("OPENADAPT_LOCALE_FILE", str(tmp_path / "locale.json"))
    monkeypatch.setenv("OPENADAPT_EXTERNAL_LOCALES_DIR", str(tmp_path / "ext_locales"))
    i18n.clear_cache()


# ------------------------------------------------------------------ locale_settings


class TestLocaleSettings:
    def test_normalize_locale(self) -> None:
        assert locale_settings.normalize_locale("zh") == "zh-CN"
        assert locale_settings.normalize_locale("zh-CN") == "zh-CN"
        assert locale_settings.normalize_locale("zh_CN.UTF-8") == "zh-CN"
        assert locale_settings.normalize_locale("zh-Hans-CN") == "zh-CN"
        assert locale_settings.normalize_locale("ZH_TW") == "zh-CN"
        assert locale_settings.normalize_locale("en") == "en"
        assert locale_settings.normalize_locale("en_US.UTF-8") == "en"
        assert locale_settings.normalize_locale("fr-FR") == "en"
        assert locale_settings.normalize_locale("") == "en"
        assert locale_settings.normalize_locale(None) == "en"

    def test_default_configured_is_auto(self) -> None:
        assert locale_settings.read_configured_locale() == "auto"

    def test_write_and_read_roundtrip(self, tmp_path: Path) -> None:
        locale_file = tmp_path / "locale.json"
        for val in ("zh-CN", "en", "auto"):
            assert locale_settings.write_configured_locale(val) == val
            assert locale_settings.read_configured_locale() == val
            data = json.loads(locale_file.read_text(encoding="utf-8"))
            assert data == {"locale": val}

    def test_write_rejects_invalid_locale(self) -> None:
        with pytest.raises(ValueError, match="Unsupported locale"):
            locale_settings.write_configured_locale("fr-FR")
        with pytest.raises(ValueError, match="Unsupported locale"):
            locale_settings.write_configured_locale("")

    def test_corrupt_locale_json_falls_back_to_auto(self, tmp_path: Path) -> None:
        (tmp_path / "locale.json").write_text("{not valid json", encoding="utf-8")
        assert locale_settings.read_configured_locale() == "auto"

    def test_resolution_priority_env_over_file_over_os(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # OS = en_US
        monkeypatch.setenv("LC_ALL", "en_US.UTF-8")
        assert locale_settings.resolve_locale() == "en"

        # OS = zh_CN when configured is auto
        monkeypatch.setenv("LC_ALL", "zh_CN.UTF-8")
        assert locale_settings.resolve_locale() == "zh-CN"

        # Explicit file overrides OS
        locale_settings.write_configured_locale("en")
        assert locale_settings.resolve_locale() == "en"

        # OPENADAPT_LANG overrides explicit file
        monkeypatch.setenv("OPENADAPT_LANG", "zh-CN")
        assert locale_settings.resolve_locale() == "zh-CN"
        status = locale_settings.get_locale_status()
        assert status["configured"] == "en"
        assert status["resolved"] == "zh-CN"
        assert status["locale"] == "zh-CN"
        assert status["managed_by_env"] is True

        # OPENADAPT_LANG=auto does not override explicit file
        monkeypatch.setenv("OPENADAPT_LANG", "auto")
        assert locale_settings.resolve_locale() == "en"
        assert locale_settings.get_locale_status()["managed_by_env"] is False


# ------------------------------------------------------------------ i18n kernel


class TestI18nKernel:
    def test_builtin_common_en_and_zh_cn(self) -> None:
        assert i18n.t("language.en", locale="en", ns="common") == "English"
        assert i18n.t("language.zh_CN", locale="zh-CN", ns="common") == "简体中文"
        assert i18n.t("action.save", locale="en", ns="common") == "Save"
        assert i18n.t("action.save", locale="zh-CN", ns="common") != "action.save"

    def test_interpolation_and_missing_param_failsafe(self) -> None:
        rendered = i18n.t(
            "language.auto_resolved",
            locale="en",
            ns="common",
            resolved="English",
        )
        assert rendered == "System default (English)"

        # Missing param preserves placeholder verbatim without raising
        preserved = i18n.t("language.auto_resolved", locale="en", ns="common")
        assert "{resolved}" in preserved

    def test_missing_key_returns_key(self) -> None:
        assert i18n.t("nonexistent.deep.key", locale="zh-CN", ns="common") == "nonexistent.deep.key"

    def test_external_override_and_allow_external_false(self, tmp_path: Path) -> None:
        ext_dir = tmp_path / "ext_locales" / "zh-CN"
        ext_dir.mkdir(parents=True)
        (ext_dir / "common.json").write_text(
            json.dumps({"action.save": "自定义保存"}, ensure_ascii=False),
            encoding="utf-8",
        )
        i18n.clear_cache()

        assert i18n.t("action.save", locale="zh-CN", ns="common") == "自定义保存"
        assert (
            i18n.t("action.save", locale="zh-CN", ns="common", allow_external=False)
            != "自定义保存"
        )

    def test_notifications_namespace_ignores_external_override(self, tmp_path: Path) -> None:
        ext_dir = tmp_path / "ext_locales" / "zh-CN"
        ext_dir.mkdir(parents=True)
        (ext_dir / "notifications.json").write_text(
            json.dumps(
                {
                    "notification.title": "LEAKED PATIENT NAME",
                    "notification.body.zero": "LEAKED BODY",
                }
            ),
            encoding="utf-8",
        )
        i18n.clear_cache()

        # Even if allow_external=True is passed, notifications namespace is structurally locked.
        assert (
            i18n.t("notification.title", locale="zh-CN", ns="notifications", allow_external=True)
            != "LEAKED PATIENT NAME"
        )
        assert (
            i18n.tp("notification.body", 0, locale="zh-CN", ns="notifications", allow_external=True)
            != "LEAKED BODY"
        )

    def test_plural_tp_en_and_zh_cn(self) -> None:
        assert i18n.tp("notification.body", 0, locale="en", ns="notifications") == (
            "Open OpenAdapt to review."
        )
        assert i18n.tp("notification.body", 1, locale="en", ns="notifications") == (
            "1 decision waiting on this computer. Open OpenAdapt to review."
        )
        assert i18n.tp("notification.body", 5, locale="en", ns="notifications") == (
            "5 decisions waiting on this computer. Open OpenAdapt to review."
        )
        zh_zero = i18n.tp("notification.body", 0, locale="zh-CN", ns="notifications")
        zh_three = i18n.tp("notification.body", 3, locale="zh-CN", ns="notifications")
        assert "OpenAdapt" in zh_zero
        assert "3" in zh_three and "OpenAdapt" in zh_three


# ------------------------------------------------------------------ dispatch


class TestDispatchLocale:
    def _make_dispatcher(self, tmp_path: Path) -> tuple[EngineDispatcher, list[tuple[str, dict]]]:
        emitted: list[tuple[str, dict]] = []
        config = EngineConfig(data_dir=tmp_path / "data")
        dispatcher = EngineDispatcher(
            config,
            services=EngineServices(config),
            emit=lambda event, data: emitted.append((event, data)),
        )
        return dispatcher, emitted

    def test_get_and_set_locale_commands(self, tmp_path: Path) -> None:
        dispatcher, emitted = self._make_dispatcher(tmp_path)
        assert "get_locale" in dispatcher.commands
        assert "set_locale" in dispatcher.commands

        res = dispatcher.dispatch("set_locale", {"locale": "zh-CN"})
        assert res is not None and res["ok"] is True
        assert res["configured"] == "zh-CN"
        assert res["resolved"] == "zh-CN"
        assert res["locale"] == "zh-CN"
        assert any(evt == "locale_changed" and data["resolved"] == "zh-CN" for evt, data in emitted)

        got = dispatcher.dispatch("get_locale", {})
        assert got is not None
        assert got["configured"] == "zh-CN"
        assert got["resolved"] == "zh-CN"

        res_en = dispatcher.dispatch("set_locale", {"locale": "en"})
        assert res_en is not None and res_en["ok"] is True
        assert res_en["resolved"] == "en"

    def test_set_locale_invalid_keeps_english_error_and_message_key(self, tmp_path: Path) -> None:
        dispatcher, emitted = self._make_dispatcher(tmp_path)
        res = dispatcher.dispatch("set_locale", {"locale": "de-DE"})
        assert res is not None and res["ok"] is False
        assert "Unsupported locale" in res["error"]
        assert "Unsupported locale" in res["message"]
        assert res["message_key"] == "common.error.invalid_locale"
        assert emitted == []


# ------------------------------------------------------------------ notifications PHI-free


class TestNotificationsI18n:
    @pytest.mark.parametrize("loc", sorted(ALLOWED_NOTIFICATION_LOCALES))
    @pytest.mark.parametrize("count", [0, 1, 2, 42])
    def test_bilingual_notifications_pass_strict_assertion(self, loc: str, count: int) -> None:
        payload = build_notification(count, locale=loc)
        assert set(payload) == set(NOTIFICATION_FIELDS)
        assert payload["open_count"] == count
        assert payload["route"] == "/"
        assert "OpenAdapt" in payload["title"]
        assert "OpenAdapt" in payload["body"]
        assert_generic_notification(payload, locale=loc)

    def test_zh_cn_notification_blocks_external_override_and_phi(self, tmp_path: Path) -> None:
        ext_dir = tmp_path / "ext_locales" / "zh-CN"
        ext_dir.mkdir(parents=True)
        (ext_dir / "notifications.json").write_text(
            json.dumps({"notification.title": "MRN 4417092", "notification.body.one": "Jane"}),
            encoding="utf-8",
        )
        i18n.clear_cache()

        hostile = {
            "title": "Jane Q. Patient",
            "body": "MRN 4417092",
            "open_count": 1,
            "route": "/patients/4417092",
            "locale": "zh-CN; DROP TABLE",
        }
        payload = notification_from_upstream(hostile, locale="zh-CN")
        assert_generic_notification(payload, locale="zh-CN")
        rendered = "".join(str(v) for v in payload.values())
        assert "MRN" not in rendered
        assert "Jane" not in rendered
        assert payload["open_count"] == 1

    def test_cross_locale_mismatch_and_unsupported_locale_fail_closed(self) -> None:
        zh_payload = build_notification(2, locale="zh-CN")
        en_payload = build_notification(2, locale="en")

        # Asserting zh-CN payload as en (or vice versa) must fail closed
        with pytest.raises(NotificationLeak, match="fixed generic title"):
            assert_generic_notification(zh_payload, locale="en")
        with pytest.raises(NotificationLeak, match="fixed generic title"):
            assert_generic_notification(en_payload, locale="zh-CN")

        # Unsupported locale in assert_generic_notification fails closed
        with pytest.raises(NotificationLeak, match="Unsupported notification locale"):
            assert_generic_notification(en_payload, locale="fr-FR")  # type: ignore[arg-type]

        # Unsupported locale in build_notification falls back strictly to built-in "en"
        fallback = build_notification(1, locale="MRN 4417092")
        assert fallback == build_notification(1, locale="en")


# ------------------------------------------------------------------ portal /api/locale & /locales


class _PortalConfig:
    portal_ingress_mode = "customer_ingress"
    portal_public_origin = "https://openadapt.clinic.example"
    portal_bind_host = ""
    portal_ingress_acknowledged = True
    portal_port = 8443


class TestPortalLocaleEndpoints:
    def _make_app(self) -> PortalApp:
        pairings = DevicePairingStore(runner_id="runner_i18n_test")
        return PortalApp(resolve_ingress(_PortalConfig()), pairings, None)

    def test_get_api_locale_reflects_configured_locale_and_security_headers(self) -> None:
        app = self._make_app()
        locale_settings.write_configured_locale("zh-CN")

        status, headers, body = app.handle("GET", "/api/locale", {}, b"")
        assert status == 200
        assert headers["X-Frame-Options"] == "DENY"
        assert headers["X-Content-Type-Options"] == "nosniff"
        assert headers["Cache-Control"].startswith("no-store")

        data = json.loads(body)
        assert data["configured"] == "zh-CN"
        assert data["resolved"] == "zh-CN"
        assert data["locale"] == "zh-CN"
        assert set(data["supported"]) == {"en", "zh-CN"}

    def test_get_portal_locale_catalog_and_rejects_traversal(self) -> None:
        app = self._make_app()

        for loc in ("en", "zh-CN"):
            status, headers, body = app.handle("GET", f"/locales/{loc}/portal.json", {}, b"")
            assert status == 200
            assert headers["Content-Type"].startswith("application/json")
            assert headers["X-Frame-Options"] == "DENY"
            parsed = json.loads(body)
            assert isinstance(parsed, dict)
            assert "portal.page.title" in parsed
            assert "portal.stops.header.title" in parsed
            assert "portal.action.verify_and_resume.short" in parsed
            if loc == "zh-CN":
                assert parsed["portal.page.title"] != "OpenAdapt decisions"

        # Reject invalid locales, other namespaces, and traversal attempts
        for bad_path in (
            "/locales/fr/portal.json",
            "/locales/en/notifications.json",
            "/locales/../en/portal.json",
            "/locales/en/../../etc/passwd",
        ):
            status, _, _ = app.handle("GET", bad_path, {}, b"")
            assert status == 404, bad_path

    def test_i18n_js_served_as_shell_asset(self) -> None:
        app = self._make_app()
        status, headers, body = app.handle("GET", "/i18n.js", {}, b"")
        assert status == 200
        assert "application/javascript" in headers["Content-Type"]
        assert b"window.oaT" in body


class TestCapabilitiesI18n:
    def test_v1_capability_report_keeps_strict_schema_and_i18n_mode_adds_keys(
        self, tmp_path: Path
    ) -> None:
        from openadapt_desktop import capabilities

        v1_report = capabilities.capability_report()
        for entry in v1_report["surfaces"].values():
            assert set(entry) == {"state", "detail", "remediation", "driver"}

        i18n_report = capabilities.capability_report(include_i18n=True)
        for entry in i18n_report["surfaces"].values():
            assert "state" in entry and "detail" in entry
            assert entry.get("detail_key", "").startswith("capability.")
            if entry["remediation"] is not None:
                assert entry.get("remediation_key", "").startswith("capability.")

        config = EngineConfig(data_dir=tmp_path / "data")
        dispatcher = EngineDispatcher(config, services=EngineServices(config))
        dispatched = dispatcher.dispatch("get_capabilities", {})
        assert dispatched is not None
        assert dispatched["surfaces"]["web"]["detail_key"].startswith("capability.web.")
