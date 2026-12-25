import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { invoke } from "@tauri-apps/api/core";
import {
  clearOverrides,
  interpolate,
  normalizeLocale,
  normalizePreference,
  registerOverrides,
  resolveLocale,
  t,
  tp,
} from "./core";
import { I18nProvider, useLocale, useT } from "./context";
import { Settings } from "../screens/Settings";
import { Welcome } from "../screens/Welcome";
import { Tasks } from "../screens/Tasks";
import { Results } from "../screens/Results";
import { WorkflowLibrary } from "../screens/WorkflowLibrary";
import { Advanced } from "../screens/Advanced";
import { Onboarding } from "../screens/Onboarding";
import { Login } from "../screens/Login";
import { RecordReview } from "../screens/RecordReview";
import { ExecutionTargetForm } from "../ui/ExecutionTargetForm";
import { resultCopy } from "../lib/outcomes";

vi.mock("@tauri-apps/api/core", () => ({
  invoke: vi.fn(),
}));

vi.mock("@tauri-apps/api/event", () => ({
  listen: vi.fn(() => Promise.resolve(() => {})),
  emit: vi.fn(() => Promise.resolve()),
}));

const mockedInvoke = vi.mocked(invoke);

beforeEach(() => {
  mockedInvoke.mockReset();
  mockedInvoke.mockImplementation(async (cmd: string) => {
    if (cmd === "engine_invoke") return null;
    if (cmd === "updater_available") return false;
    return null;
  });
  document.documentElement.lang = "";
  clearOverrides();
});

afterEach(() => {
  cleanup();
  delete (window as unknown as Record<string, unknown>).__TAURI_INTERNALS__;
  clearOverrides();
});

describe("i18n core", () => {
  it("normalizes locale strings (zh* -> zh-CN, else en)", () => {
    expect(normalizeLocale("zh")).toBe("zh-CN");
    expect(normalizeLocale("zh-CN")).toBe("zh-CN");
    expect(normalizeLocale("zh_Hans_CN")).toBe("zh-CN");
    expect(normalizeLocale("zh-TW")).toBe("zh-CN");
    expect(normalizeLocale("en-US")).toBe("en");
    expect(normalizeLocale("fr-FR")).toBe("en");
    expect(normalizeLocale("")).toBe("en");
    expect(normalizeLocale(null)).toBe("en");
  });

  it("normalizes preferences and resolves auto", () => {
    expect(normalizePreference("auto")).toBe("auto");
    expect(normalizePreference("system")).toBe("auto");
    expect(normalizePreference("zh-CN")).toBe("zh-CN");
    expect(normalizePreference("en")).toBe("en");
    expect(resolveLocale("auto", "zh-Hans")).toBe("zh-CN");
    expect(resolveLocale("auto", "en-US")).toBe("en");
    expect(resolveLocale("zh-CN", "en-US")).toBe("zh-CN");
  });

  it("interpolates {var} placeholders and leaves unknown placeholders intact", () => {
    expect(interpolate("Hello {name}!", { name: "OpenAdapt" })).toBe("Hello OpenAdapt!");
    expect(interpolate("Item {n} of {total}", { n: 2 })).toBe("Item 2 of {total}");
    expect(interpolate("No params here")).toBe("No params here");
  });

  it("supports fallback chain: override -> target locale -> en -> key", () => {
    expect(t("settings.title", undefined, { locale: "en" })).toBe("Settings");
    expect(t("settings.title", undefined, { locale: "zh-CN" })).toBe("设置");
    expect(t("nonexistent.key", undefined, { locale: "zh-CN" })).toBe("nonexistent.key");

    registerOverrides("zh-CN", "desktop", { "settings.title": "自定义设置" });
    expect(t("settings.title", undefined, { locale: "zh-CN" })).toBe("自定义设置");
    clearOverrides();
    expect(t("settings.title", undefined, { locale: "zh-CN" })).toBe("设置");
  });

  it("selects plural forms via tp()", () => {
    expect(tp("tasks.steps", 1, undefined, { locale: "en" })).toBe("1 step");
    expect(tp("tasks.steps", 5, undefined, { locale: "en" })).toBe("5 steps");
    expect(tp("tasks.steps", 1, undefined, { locale: "zh-CN" })).toBe("1 步");
    expect(tp("tasks.steps", 5, undefined, { locale: "zh-CN" })).toBe("5 步");
  });
});

describe("I18nProvider hot-switch & backend/tray sync", () => {
  function Probe() {
    const { t: tt, locale } = useT("settings");
    const { preference, setLocale } = useLocale();
    return (
      <div>
        <span data-testid="locale">{locale}</span>
        <span data-testid="pref">{preference}</span>
        <h1>{tt("title")}</h1>
        <button type="button" onClick={() => void setLocale("zh-CN")}>
          to-zh
        </button>
        <button type="button" onClick={() => void setLocale("en")}>
          to-en
        </button>
      </div>
    );
  }

  it("defaults to en in jsdom and hot-switches immediately while syncing backend and Tauri tray", async () => {
    (window as unknown as Record<string, unknown>).__TAURI_INTERNALS__ = {};
    render(
      <I18nProvider syncBackend={false}>
        <Probe />
      </I18nProvider>,
    );

    expect(screen.getByTestId("locale").textContent).toBe("en");
    expect(screen.getByRole("heading", { level: 1 }).textContent).toBe("Settings");
    expect(document.documentElement.lang).toBe("en");

    fireEvent.click(screen.getByText("to-zh"));

    expect(screen.getByTestId("locale").textContent).toBe("zh-CN");
    expect(screen.getByRole("heading", { level: 1 }).textContent).toBe("设置");
    expect(document.documentElement.lang).toBe("zh-CN");

    await waitFor(() => {
      expect(mockedInvoke).toHaveBeenCalledWith("engine_invoke", {
        cmd: "set_locale",
        params: { locale: "zh-CN" },
      });
      expect(mockedInvoke).toHaveBeenCalledWith("set_tray_locale", {
        locale: "zh-CN",
      });
    });

    fireEvent.click(screen.getByText("to-en"));
    expect(screen.getByRole("heading", { level: 1 }).textContent).toBe("Settings");
    expect(document.documentElement.lang).toBe("en");
  });

  it("hydrates locale from Python backend get_locale on mount", async () => {
    mockedInvoke.mockImplementation(async (cmd: string, args?: unknown) => {
      const payload = args as { cmd?: string } | undefined;
      if (cmd === "engine_invoke" && payload?.cmd === "get_locale") {
        return { ok: true, configured: "zh-CN", resolved: "zh-CN" };
      }
      return null;
    });

    render(
      <I18nProvider>
        <Probe />
      </I18nProvider>,
    );

    await waitFor(() => {
      expect(screen.getByTestId("locale").textContent).toBe("zh-CN");
      expect(screen.getByRole("heading", { level: 1 }).textContent).toBe("设置");
    });
  });
});

describe("Settings language selector", () => {
  it("switches UI live between English and Simplified Chinese", async () => {
    render(
      <I18nProvider syncBackend={false}>
        <Settings
          auth={{ authenticated: false }}
          onConnectCloud={() => {}}
          onSignedOut={() => {}}
        />
      </I18nProvider>,
    );

    expect(screen.getByRole("heading", { level: 1 }).textContent).toBe("Settings");
    expect(screen.getByRole("button", { name: "简体中文" })).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "简体中文" }));

    expect(screen.getByRole("heading", { level: 1 }).textContent).toBe("设置");
    expect(screen.getByText("语言与地区")).toBeTruthy();
    expect(screen.getByText("数据存储位置")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "English" }));
    expect(screen.getByRole("heading", { level: 1 }).textContent).toBe("Settings");
  });
});

describe("zh-CN screen rendering smoke tests", () => {
  it("renders Welcome in zh-CN", () => {
    render(
      <I18nProvider initialLocale="zh-CN" initialPreference="zh-CN" syncBackend={false}>
        <Welcome onSample={() => {}} onShow={() => {}} onConnectCloud={() => {}} />
      </I18nProvider>,
    );
    expect(
      screen.getByRole("heading", { name: "向 OpenAdapt 演示一次工作流，即可稳定重复执行。" }),
    ).toBeTruthy();
    expect(screen.getByText("在示例应用中体验")).toBeTruthy();
  });

  it("renders Tasks, Results, WorkflowLibrary, Advanced, Onboarding, and Login in zh-CN", async () => {
    const noop = () => {};
    const { rerender } = render(
      <I18nProvider initialLocale="zh-CN" initialPreference="zh-CN" syncBackend={false}>
        <Tasks
          attention={0}
          onShow={noop}
          onSample={noop}
          onCheck={noop}
          onRun={noop}
          onNeedsYou={noop}
          onWatch={noop}
          onExactChecks={noop}
          onTeach={noop}
        />
      </I18nProvider>,
    );
    expect(screen.getByRole("heading", { level: 1, name: "工作流" })).toBeTruthy();

    rerender(
      <I18nProvider initialLocale="zh-CN" initialPreference="zh-CN" syncBackend={false}>
        <Results onNeedsYou={noop} />
      </I18nProvider>,
    );
    expect(screen.getByRole("heading", { level: 1, name: "执行结果" })).toBeTruthy();

    rerender(
      <I18nProvider initialLocale="zh-CN" initialPreference="zh-CN" syncBackend={false}>
        <WorkflowLibrary onQualify={noop} onWatch={noop} onTeach={noop} onRecord={noop} />
      </I18nProvider>,
    );
    expect(screen.getByRole("button", { name: "新建录制" })).toBeTruthy();

    rerender(
      <I18nProvider initialLocale="zh-CN" initialPreference="zh-CN" syncBackend={false}>
        <Advanced
          onExactChecks={noop}
          onLibrary={noop}
          onRecord={noop}
          onRunner={noop}
          onPhone={noop}
          onSetup={noop}
        />
      </I18nProvider>,
    );
    expect(screen.getByRole("heading", { level: 1, name: "高级工具" })).toBeTruthy();

    rerender(
      <I18nProvider initialLocale="zh-CN" initialPreference="zh-CN" syncBackend={false}>
        <Onboarding />
      </I18nProvider>,
    );
    expect(screen.getByRole("heading", { level: 1, name: "录制设置" })).toBeTruthy();

    rerender(
      <I18nProvider initialLocale="zh-CN" initialPreference="zh-CN" syncBackend={false}>
        <Login onAuthed={noop} onLocal={noop} />
      </I18nProvider>,
    );
    expect(screen.getByRole("button", { name: "使用浏览器登录" })).toBeTruthy();
  });

  it("renders RecordReview and ExecutionTargetForm with backend capability detail_key/remediation_key in zh-CN", () => {
    render(
      <I18nProvider initialLocale="zh-CN" initialPreference="zh-CN" syncBackend={false}>
        <RecordReview firstWorkflow onCompiled={() => {}} />
        <ExecutionTargetForm
          idPrefix="cap-test"
          target={{ backend: "web" }}
          onChange={() => {}}
          capabilities={{
            schema: "openadapt.capabilities/v1",
            generated_at: "2026-01-01T00:00:00Z",
            host: { os: "Darwin", os_version: "24", arch: "arm64", app_version: "0.35.6" },
            surfaces: {
              web: {
                state: "driver_required",
                detail: "Playwright is installed but no Chromium build was found in the ms-playwright cache.",
                detail_key: "capability.web.chromium_missing.detail",
                remediation: "Run: python -m playwright install chromium (Desktop also installs it automatically when a web recording or replay starts).",
                remediation_key: "capability.web.chromium_missing.remediation",
                driver: null,
              },
            },
          }}
        />
      </I18nProvider>,
    );

    expect(screen.getByRole("heading", { level: 1, name: "向 OpenAdapt 演示工作流" })).toBeTruthy();
    expect(screen.getByText("选择一个您能亲自验证的工作流")).toBeTruthy();
    expect(screen.getByText("需要驱动组件")).toBeTruthy();
    const detail = screen.getByTestId("cap-test-capability-detail").textContent ?? "";
    expect(detail).toContain("已安装 Playwright，但在 ms-playwright 缓存中未找到 Chromium 浏览器。");
    expect(detail).toContain("python -m playwright install chromium");
    expect(resultCopy({ key: "done_checked", nothingWritten: false }).label).toBe("已完成并校验");
  });
});
