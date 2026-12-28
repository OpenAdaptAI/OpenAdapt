// What the operating system does when someone opens a new, unsigned version,
// and how to get past it. It states the current state only: these builds
// aren't signed, and no date is promised here. RELEASES.md tracks the signed
// release. Each platform gets its own steps; Linux never gets Windows text.
import { useT } from "../i18n/context";
import { Callout } from "./primitives";

export type DesktopPlatform = "mac" | "windows" | "linux" | "other";

export function detectPlatform(
  nav: { platform?: string; userAgent?: string } | undefined =
    typeof navigator !== "undefined" ? navigator : undefined,
): DesktopPlatform {
  const hint = `${nav?.platform ?? ""} ${nav?.userAgent ?? ""}`;
  if (/Mac/i.test(hint)) return "mac";
  if (/Win/i.test(hint)) return "windows";
  if (/Linux|X11/i.test(hint)) return "linux";
  return "other";
}

export function OsWarning({
  platform = detectPlatform(),
}: {
  platform?: DesktopPlatform;
}) {
  const { t } = useT();
  if (platform === "mac") {
    return (
      <Callout tone="info" title={t("ui.os_warning.mac_title")}>
        {t("ui.os_warning.mac_body")}
      </Callout>
    );
  }
  if (platform === "windows") {
    return (
      <Callout tone="info" title={t("ui.os_warning.win_title")}>
        {t("ui.os_warning.win_body")}
      </Callout>
    );
  }
  if (platform === "linux") {
    return (
      <Callout tone="info" title={t("ui.os_warning.linux_title")}>
        {t("ui.os_warning.linux_body")}
      </Callout>
    );
  }
  return null;
}
