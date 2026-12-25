// Decision portal — Desktop's half of the mobile attended-decision loop.
//
// This screen is lifecycle and pairing only. It shows where the portal is
// published, mints one-use QR pairings, displays the matching code the phone
// must also show, and lists paired devices. It renders no question, no
// evidence, and no action: those belong to openadapt-flow and are shown on the
// phone, not here.
import { useCallback, useEffect, useState } from "react";
import { useT } from "../i18n/context";
import { CMD, engineInvoke, engineTry } from "../lib/engine";
import { Button, Callout, Card, CardHead, EmptyState, Pill } from "../ui/primitives";

type Ingress = {
  configured?: boolean;
  mode?: string;
  bind_host?: string;
  loopback_only?: boolean;
  public_origin?: string;
  reachable_from_phone?: boolean;
  error?: string;
};

type Device = {
  session_id: string;
  device_label: string;
  approved: boolean;
  expires_in_s: number;
};

type PortalStatus = {
  running: boolean;
  console_alive?: boolean;
  ingress: Ingress;
  port?: number;
  devices: Device[];
  error?: string | null;
};

type Pairing = {
  pairing_id: string;
  url: string;
  expires_in_s: number;
  reachable_from_phone: boolean;
  qr_svg?: string | null;
  note?: string;
};

type PairingStatus = {
  state: "pending" | "claimed" | "approved" | "expired" | "cancelled";
  expires_in_s: number;
  attempts_remaining: number;
  device_label?: string | null;
};

const STOPPED: PortalStatus = { running: false, ingress: {}, devices: [] };

export function DecisionPortal() {
  const { t, tp } = useT();
  const [status, setStatus] = useState<PortalStatus>(STOPPED);
  const [pairing, setPairing] = useState<Pairing | null>(null);
  const [scan, setScan] = useState<PairingStatus | null>(null);
  const [confirmCode, setConfirmCode] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const refresh = useCallback(async () => {
    setStatus(await engineTry<PortalStatus>(CMD.PORTAL_STATUS, {}, STOPPED));
  }, []);

  useEffect(() => {
    void refresh();
    const timer = setInterval(refresh, 5000);
    return () => clearInterval(timer);
  }, [refresh]);

  // Poll the open pairing so the operator sees the scanned device's code and
  // can compare it before approving. The five-minute deadline is enforced by
  // the engine; this countdown is only a hint.
  useEffect(() => {
    if (!pairing) return;
    let live = true;
    const tick = async () => {
      const next = await engineTry<PairingStatus | null>(
        CMD.PORTAL_PAIRING_STATUS,
        { pairing_id: pairing.pairing_id },
        null,
      );
      if (!live) return;
      setScan(next);
      if (next && (next.state === "expired" || next.state === "cancelled")) {
        setPairing(null);
      }
      if (next && next.state === "approved") {
        setPairing(null);
        void refresh();
      }
    };
    void tick();
    const timer = setInterval(tick, 1500);
    return () => {
      live = false;
      clearInterval(timer);
    };
  }, [pairing, refresh]);

  const act = async (fn: () => Promise<unknown>) => {
    setBusy(true);
    setError(null);
    try {
      await fn();
    } catch (thrown) {
      setError(String(thrown));
    } finally {
      setBusy(false);
      void refresh();
    }
  };

  const ingress = status.ingress || {};
  const published = ingress.reachable_from_phone === true;

  return (
    <div className="content">
      <header className="page-head">
        <h2>{t("portal_screen.title")}</h2>
        <span className="page-sub">{t("portal_screen.sub")}</span>
      </header>

      {error && <Callout tone="warn">{error}</Callout>}

      <Card>
        <CardHead
          title={status.running ? t("portal_screen.status.running_title") : t("portal_screen.status.stopped_title")}
          sub={
            status.running
              ? t("portal_screen.status.listening", {
                  host: ingress.bind_host ?? "",
                  port: status.port ?? "",
                })
              : t("portal_screen.status.start_sub")
          }
        />
        <div className="row">
          <Pill tone={status.running ? "ok" : "neutral"}>
            {status.running ? t("portal_screen.pill.running") : t("portal_screen.pill.stopped")}
          </Pill>
          <Pill tone={published ? "ok" : "neutral"}>
            {published ? t("portal_screen.pill.published") : t("portal_screen.pill.local_only")}
          </Pill>
          {status.running && status.console_alive === false && (
            <Pill tone="warn">{t("portal_screen.pill.console_stopped")}</Pill>
          )}
        </div>
        <div className="row">
          {status.running ? (
            <Button
              variant="ghost"
              disabled={busy}
              onClick={() => act(() => engineInvoke(CMD.PORTAL_STOP, {}))}
            >
              {t("portal_screen.stop_button")}
            </Button>
          ) : (
            <Button
              variant="primary"
              disabled={busy}
              onClick={() => act(() => engineInvoke(CMD.PORTAL_START, {}))}
            >
              {t("portal_screen.start_button")}
            </Button>
          )}
        </div>
      </Card>

      {!published && (
        <Callout tone="info">
          {t("portal_screen.local_callout_1")} <code>portal_ingress_mode</code> {t("portal_screen.local_callout_to")}{" "}
          <code>customer_ingress</code>, {t("portal_screen.local_callout_set")} <code>portal_public_origin</code> {t("portal_screen.local_callout_2")}{" "}
          <code>portal_ingress_acknowledged</code> {t("portal_screen.local_callout_3")}
          {ingress.error ? ` ${ingress.error}` : ""}
        </Callout>
      )}

      <Card>
        <CardHead
          title={t("portal_screen.pair.title")}
          sub={t("portal_screen.pair.sub")}
        />
        {!status.running && <p className="page-sub">{t("portal_screen.pair.start_first")}</p>}
        {status.running && !pairing && (
          <Button
            variant="primary"
            disabled={busy}
            onClick={() =>
              act(async () =>
                setPairing(await engineInvoke<Pairing>(CMD.PORTAL_CREATE_PAIRING, {})),
              )
            }
          >
            {t("portal_screen.pair.show_code")}
          </Button>
        )}
        {pairing && (
          <div className="pairing-panel">
            {pairing.qr_svg ? (
              // An inert data-URI image, rendered locally by the engine from
              // the pairing link. The link never leaves this machine, and an
              // image element cannot execute anything the encoder produced.
              <img
                className="pairing-qr"
                alt={t("portal_screen.pair.qr_alt")}
                src={pairing.qr_svg}
              />
            ) : (
              <p className="page-sub">
                {t("portal_screen.pair.open_link")} <code>{pairing.url}</code>
              </p>
            )}
            {scan?.state === "claimed" ? (
              <div className="stack">
                <p className="page-sub">
                  {t("portal_screen.pair.claimed", {
                    device: scan.device_label ?? t("portal_screen.pair.default_device"),
                  })}
                </p>
                <input
                  className="pairing-input"
                  aria-label={t("portal_screen.pair.code_aria")}
                  autoComplete="off"
                  spellCheck={false}
                  maxLength={7}
                  placeholder="ABC-123"
                  value={confirmCode}
                  onChange={(event) => setConfirmCode(event.target.value)}
                />
                {scan.attempts_remaining < 3 && (
                  <span className="page-sub">
                    {tp("portal_screen.pair.attempts_left", scan.attempts_remaining)}
                  </span>
                )}
              </div>
            ) : (
              <p className="page-sub">{t("portal_screen.pair.scan_hint")}</p>
            )}
            {pairing.note && <Callout tone="info">{pairing.note}</Callout>}
            <div className="row">
              <Button
                variant="primary"
                disabled={busy || scan?.state !== "claimed" || !confirmCode}
                onClick={() =>
                  act(async () => {
                    await engineInvoke(CMD.PORTAL_APPROVE_PAIRING, {
                      pairing_id: pairing.pairing_id,
                      confirm_code: confirmCode,
                    });
                    setPairing(null);
                    setScan(null);
                    setConfirmCode("");
                  })
                }
              >
                {t("portal_screen.pair.approve_button")}
              </Button>
              <Button
                variant="ghost"
                disabled={busy}
                onClick={() =>
                  act(async () => {
                    await engineInvoke(CMD.PORTAL_CANCEL_PAIRING, {
                      pairing_id: pairing.pairing_id,
                    });
                    setPairing(null);
                    setScan(null);
                    setConfirmCode("");
                  })
                }
              >
                {t("common.cancel")}
              </Button>
            </div>
          </div>
        )}
      </Card>

      <Card>
        <CardHead
          title={t("portal_screen.devices.title")}
          sub={t("portal_screen.devices.sub")}
        />
        {status.devices.length === 0 ? (
          <EmptyState
            title={t("portal_screen.devices.empty_title")}
            body={t("portal_screen.devices.empty_body")}
          />
        ) : (
          <ul className="list">
            {status.devices.map((device) => (
              <li key={device.session_id} className="list-row">
                <span>{device.device_label}</span>
                <Pill tone={device.approved ? "ok" : "warn"}>
                  {device.approved
                    ? t("portal_screen.devices.paired")
                    : t("portal_screen.devices.awaiting")}
                </Pill>
                <Button
                  size="sm"
                  variant="danger"
                  disabled={busy}
                  onClick={() =>
                    act(() =>
                      engineInvoke(CMD.PORTAL_REVOKE_DEVICE, {
                        session_id: device.session_id,
                      }),
                    )
                  }
                >
                  {t("portal_screen.devices.remove")}
                </Button>
              </li>
            ))}
          </ul>
        )}
      </Card>
    </div>
  );
}
