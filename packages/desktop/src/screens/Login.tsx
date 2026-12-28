// Cloud sign-in, reached from the welcome screen or Settings. OpenAdapt works
// on this computer without an account; Cloud connection stays optional through
// browser sign-in or a one-time token stored in the OS keychain.
import { useState } from "react";
import { useT } from "../i18n/context";
import { CMD, engineInvoke, openExternal } from "../lib/engine";
import type { AuthStatus } from "../lib/types";
import { Button, Card, CardHead, Field, Callout } from "../ui/primitives";

const DEFAULT_HOST = "https://app.openadapt.ai";
const INGEST_SETTINGS_URL = `${DEFAULT_HOST}/dashboard/settings/ingest`;

export function Login({
  onAuthed,
  onLocal,
}: {
  onAuthed: (s: AuthStatus) => void;
  onLocal: () => void;
}) {
  const { t } = useT();
  const [busy, setBusy] = useState<"browser" | "paste" | null>(null);
  const [token, setToken] = useState("");
  const [host, setHost] = useState(DEFAULT_HOST);
  const [error, setError] = useState<string | null>(null);

  async function loginBrowser() {
    setBusy("browser");
    setError(null);
    try {
      const s = await engineInvoke<AuthStatus>(CMD.LOGIN_BROWSER, { host });
      onAuthed(s);
    } catch (e) {
      setError(t("login.error_browser_fallback", { error: String(e) }));
    } finally {
      setBusy(null);
    }
  }

  async function loginPaste() {
    if (!token.trim()) {
      setError(t("login.error_paste_first"));
      return;
    }
    setBusy("paste");
    setError(null);
    try {
      const s = await engineInvoke<AuthStatus>(CMD.LOGIN_PASTE, {
        token: token.trim(),
        host,
      });
      onAuthed(s);
    } catch (e) {
      setError(String(e));
    } finally {
      setBusy(null);
    }
  }

  return (
    <div className="center-stage">
      <Card className="auth-card">
        <CardHead
          title={t("login.title")}
          sub={t("login.sub")}
        />

        <Button
          variant="primary"
          block
          disabled={busy !== null}
          onClick={loginBrowser}
        >
          {busy === "browser" ? t("login.browser_waiting") : t("login.browser_button")}
        </Button>
        <p className="hint" style={{ marginTop: "var(--space-2)" }}>
          {t("login.browser_hint")}
        </p>

        <div className="divider">{t("login.divider_paste")}</div>

        <Field
          label={t("login.token_label")}
          hint={t("login.token_hint")}
        >
          <input
            className="input mono"
            placeholder="oai_ingest_…"
            value={token}
            onChange={(e) => setToken(e.target.value)}
            spellCheck={false}
          />
        </Field>

        <div className="row">
          <Button
            variant="ghost"
            disabled={busy !== null}
            onClick={loginPaste}
          >
            {busy === "paste" ? t("login.validating") : t("login.use_token")}
          </Button>
          <Button variant="ghost" onClick={() => openExternal(INGEST_SETTINGS_URL)}>
            {t("login.open_cloud_settings")}
          </Button>
        </div>

        <details className="technical">
          <summary>{t("settings.account.cloud_address")}</summary>
          <div className="technical-body">
            <Field label={t("settings.account.host")}>
              <input
                className="input"
                value={host}
                onChange={(e) => setHost(e.target.value)}
                spellCheck={false}
              />
            </Field>
          </div>
        </details>

        <div className="divider">{t("login.divider_or")}</div>

        <Button variant="ghost" block disabled={busy !== null} onClick={onLocal}>
          {t("login.continue_local")}
        </Button>

        {error && (
          <div style={{ marginTop: "var(--space-4)" }}>
            <Callout tone="warn" title={t("login.error_title")}>
              {error}
            </Callout>
          </div>
        )}
      </Card>
    </div>
  );
}
