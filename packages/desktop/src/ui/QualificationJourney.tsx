import { useT } from "../i18n/context";
import { qualificationJourney } from "../lib/qualificationJourney";
import type { QualificationProject } from "../lib/types";
import { Card, CardHead } from "./primitives";

function stateLabelKey(state: ReturnType<typeof qualificationJourney>[number]["state"]): string {
  if (state === "complete") return "ui.journey.complete";
  if (state === "current") return "ui.journey.next";
  if (state === "ready") return "ui.journey.ready";
  return "ui.journey.waiting";
}

export function QualificationJourney({
  project,
}: {
  project: QualificationProject;
}) {
  const { t } = useT();
  const steps = qualificationJourney(project);
  const active =
    steps.find((step) => step.state === "current") ||
    steps.find((step) => step.state === "ready") ||
    steps[steps.length - 1];

  function openStep(targetId: string) {
    document.getElementById(targetId)?.scrollIntoView({
      behavior: "smooth",
      block: "start",
    });
  }

  return (
    <Card className="qualification-journey" data-testid="qualification-journey">
      <CardHead
        title={
          active
            ? t("ui.journey.next_title", { label: active.label })
            : t("ui.journey.ready_title")
        }
        sub={active?.detail}
      />
      <ol className="qualification-journey-steps">
        {steps.map((step, index) => (
          <li
            className={`qualification-journey-step ${step.state}`}
            key={step.id}
          >
            <button
              className="qualification-journey-button"
              type="button"
              title={step.detail}
              aria-label={t("ui.journey.open_aria", { label: step.label })}
              onClick={() => openStep(step.targetId)}
            >
              <span className="qualification-journey-index" aria-hidden="true">
                {step.state === "complete" ? "✓" : index + 1}
              </span>
              <span className="qualification-journey-copy">
                <strong>{step.label}</strong>
                <span className="qualification-journey-state">
                  {t(stateLabelKey(step.state))}
                </span>
              </span>
            </button>
          </li>
        ))}
      </ol>
    </Card>
  );
}
