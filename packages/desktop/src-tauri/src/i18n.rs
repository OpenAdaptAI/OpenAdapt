// Lightweight, zero-dependency locale lookup for the native Tauri tray.
//
// Keys and values mirror `locales/{en,zh-CN}/tray_native.json` 1:1 (verified
// by unit tests in this module). Keeping a static table avoids runtime I/O or
// heavy i18n crates while guaranteeing infallible `&'static str` lookups.

pub const LOCALE_EN: &str = "en";
pub const LOCALE_ZH_CN: &str = "zh-CN";

/// Normalize an arbitrary locale tag into a supported built-in locale.
///
/// Any Chinese tag (`"zh"`, `"zh-CN"`, `"zh_CN"`, `"zh-Hans"`, etc.) maps to
/// `"zh-CN"`. Everything else (including `"auto"`, `"en-US"`, or unknown tags)
/// falls back to `"en"`.
pub fn normalize_locale(locale: &str) -> &'static str {
    let trimmed = locale.trim();
    let lower = trimmed.to_ascii_lowercase();
    if lower == "zh" || lower.starts_with("zh-") || lower.starts_with("zh_") {
        LOCALE_ZH_CN
    } else {
        LOCALE_EN
    }
}

fn lookup_exact(locale: &str, key: &str) -> Option<&'static str> {
    match locale {
        LOCALE_ZH_CN => match key {
            "tray.tooltip.default" => Some("OpenAdapt Desktop"),
            "tray.tooltip.shadow_on" => Some("OpenAdapt Desktop：影子模式已开启"),
            "tray.tooltip.shadow_paused" => Some("OpenAdapt Desktop：影子模式已暂停"),
            "tray.title.shadow_on" => Some("影子"),
            "tray.title.shadow_paused" => Some("影子已暂停"),
            "tray.open_openadapt" => Some("打开 OpenAdapt"),
            "tray.shadow.checking" => Some("影子模式：检查中…"),
            "tray.shadow.on" => Some("影子模式：已开启"),
            "tray.shadow.paused" => Some("影子模式：已暂停"),
            "tray.shadow.off" => Some("影子模式：已关闭"),
            "tray.shadow.pause" => Some("暂停影子模式"),
            "tray.shadow.resume" => Some("恢复影子模式"),
            "tray.shadow.settings" => Some("影子模式设置…"),
            "tray.quit" => Some("退出"),
            _ => None,
        },
        LOCALE_EN => match key {
            "tray.tooltip.default" => Some("OpenAdapt Desktop"),
            "tray.tooltip.shadow_on" => Some("OpenAdapt Desktop: shadow mode is on"),
            "tray.tooltip.shadow_paused" => Some("OpenAdapt Desktop: shadow mode is paused"),
            "tray.title.shadow_on" => Some("Shadow"),
            "tray.title.shadow_paused" => Some("Shadow paused"),
            "tray.open_openadapt" => Some("Open OpenAdapt"),
            "tray.shadow.checking" => Some("Shadow mode: checking…"),
            "tray.shadow.on" => Some("Shadow mode: on"),
            "tray.shadow.paused" => Some("Shadow mode: paused"),
            "tray.shadow.off" => Some("Shadow mode: off"),
            "tray.shadow.pause" => Some("Pause shadow mode"),
            "tray.shadow.resume" => Some("Resume shadow mode"),
            "tray.shadow.settings" => Some("Shadow mode settings…"),
            "tray.quit" => Some("Quit"),
            _ => None,
        },
        _ => None,
    }
}

/// Look up a tray translation key with fallback chain:
/// normalized target locale -> `"en"` -> `key`.
pub fn t<'a>(locale: &str, key: &'a str) -> &'a str {
    let normalized = normalize_locale(locale);
    lookup_exact(normalized, key)
        .or_else(|| lookup_exact(LOCALE_EN, key))
        .unwrap_or(key)
}

#[cfg(test)]
mod tests {
    use std::collections::BTreeMap;
    use std::path::PathBuf;

    use super::{normalize_locale, t, LOCALE_EN, LOCALE_ZH_CN};

    const ALL_KEYS: &[&str] = &[
        "tray.tooltip.default",
        "tray.tooltip.shadow_on",
        "tray.tooltip.shadow_paused",
        "tray.title.shadow_on",
        "tray.title.shadow_paused",
        "tray.open_openadapt",
        "tray.shadow.checking",
        "tray.shadow.on",
        "tray.shadow.paused",
        "tray.shadow.off",
        "tray.shadow.pause",
        "tray.shadow.resume",
        "tray.shadow.settings",
        "tray.quit",
    ];

    #[test]
    fn normalize_locale_handles_zh_variants_and_fallbacks() {
        for raw in [
            "zh", "zh-CN", "zh-cn", "ZH-CN", "zh_CN", "zh-Hans", " zh-SG ",
        ] {
            assert_eq!(normalize_locale(raw), LOCALE_ZH_CN, "raw={raw:?}");
        }
        for raw in ["en", "en-US", "auto", "", "fr-FR", "ja-JP"] {
            assert_eq!(normalize_locale(raw), LOCALE_EN, "raw={raw:?}");
        }
    }

    #[test]
    fn lookup_returns_expected_en_zh_cn_and_key_fallback() {
        assert_eq!(t("en", "tray.open_openadapt"), "Open OpenAdapt");
        assert_eq!(t("zh-CN", "tray.open_openadapt"), "打开 OpenAdapt");
        assert_eq!(t("zh", "tray.quit"), "退出");
        assert_eq!(t("fr", "tray.quit"), "Quit");
        assert_eq!(t("zh-CN", "tray.unknown.key"), "tray.unknown.key");
    }

    #[test]
    fn static_catalog_matches_tray_native_json_source_of_truth() {
        let manifest_dir = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
        for locale in [LOCALE_EN, LOCALE_ZH_CN] {
            let synced_path = manifest_dir
                .join("locales")
                .join(locale)
                .join("tray_native.json");
            let root_path = manifest_dir
                .join("..")
                .join("..")
                .join("..")
                .join("locales")
                .join(locale)
                .join("tray_native.json");
            let path = if synced_path.exists() {
                synced_path
            } else {
                root_path
            };
            let raw = std::fs::read_to_string(&path)
                .unwrap_or_else(|e| panic!("failed to read {}: {e}", path.display()));
            let catalog: BTreeMap<String, String> = serde_json::from_str(&raw)
                .unwrap_or_else(|e| panic!("failed to parse {}: {e}", path.display()));

            assert_eq!(
                catalog.len(),
                ALL_KEYS.len(),
                "key count mismatch for {locale} in {}",
                path.display()
            );
            for (key, expected) in &catalog {
                assert_eq!(
                    t(locale, key.as_str()),
                    expected.as_str(),
                    "mismatch for {locale}:{key}"
                );
            }
        }
    }
}
