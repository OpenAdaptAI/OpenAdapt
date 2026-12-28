// First screen. It says what OpenAdapt does in one sentence, shows the three
// steps, and offers two ways in. Neither needs an account, and the sample
// needs no operating-system permission. Cloud sign-in stays one click away.
import { useT } from "../i18n/context";
import { ChoiceButton } from "../ui/simple";

const STEP_KEYS = [
  { titleKey: "welcome.step1.title", bodyKey: "welcome.step1.body" },
  { titleKey: "welcome.step2.title", bodyKey: "welcome.step2.body" },
  { titleKey: "welcome.step3.title", bodyKey: "welcome.step3.body" },
] as const;

export function Welcome({
  onSample,
  onShow,
  onConnectCloud,
}: {
  onSample: () => void;
  onShow: () => void;
  onConnectCloud: () => void;
}) {
  const { t } = useT();
  return (
    <div className="content simple welcome">
      <section className="welcome-hero">
        <h1>{t("welcome.hero_title")}</h1>
        <p className="welcome-lead">{t("welcome.hero_lead")}</p>
      </section>

      <ol className="welcome-steps">
        {STEP_KEYS.map((step, index) => (
          <li key={step.titleKey}>
            <span className="welcome-step-number" aria-hidden="true">
              {index + 1}
            </span>
            <div>
              <strong>{t(step.titleKey)}</strong>
              <span>{t(step.bodyKey)}</span>
            </div>
          </li>
        ))}
      </ol>

      <div className="choice-row">
        <ChoiceButton
          tone="primary"
          title={t("welcome.choice_sample.title")}
          sub={t("welcome.choice_sample.sub")}
          onClick={onSample}
        />
        <ChoiceButton
          title={t("welcome.choice_show.title")}
          sub={t("welcome.choice_show.sub")}
          onClick={onShow}
        />
      </div>

      <p className="welcome-foot">
        {t("welcome.foot_prefix")}{" "}
        <button type="button" className="link-button" onClick={onConnectCloud}>
          {t("welcome.connect_cloud")}
        </button>
      </p>
    </div>
  );
}
