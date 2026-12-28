// Usage stats the window can report: which screen, which setup step, and the
// update link. Names only. A route's id, target and task never go in, and the
// engine sends nothing unless the person chose Share.
import { CMD, engineTry } from "./engine";

export type WindowEvent =
  | { event: "view_navigated"; view: string }
  | {
      event: "onboarding_step_viewed" | "onboarding_step_completed";
      step: "welcome" | "recording_setup";
    }
  | { event: "update_clicked" };

/** Report one window event. Never throws and never blocks the screen. */
export function recordWindowEvent(event: WindowEvent): void {
  void engineTry(CMD.RECORD_WINDOW_EVENT, { ...event }, null);
}
