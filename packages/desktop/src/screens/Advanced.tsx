// Advanced: every expert tool, one click behind the gear. Nothing here was
// removed from the engine; the operator screens use the same commands.
import { useEffect, useId, useState } from "react";
import { useT } from "../i18n/context";
import { CMD, engineTry } from "../lib/engine";
import { groupTasks } from "../lib/tasks";
import type { Workflow } from "../lib/types";
import { Button, Field } from "../ui/primitives";
import { PageHead } from "../ui/simple";

export function Advanced({
  onExactChecks,
  onLibrary,
  onRecord,
  onRunner,
  onPhone,
  onSetup,
}: {
  onExactChecks: (workflowId: string) => void;
  onLibrary: () => void;
  onRecord: () => void;
  onRunner: () => void;
  onPhone: () => void;
  onSetup: () => void;
}) {
  const { t } = useT();
  const id = useId();
  const [workflows, setWorkflows] = useState<Workflow[]>([]);
  const [chosen, setChosen] = useState("");
  useEffect(() => {
    void engineTry<Workflow[]>(CMD.GET_WORKFLOWS, {}, []).then((list) =>
      setWorkflows(Array.isArray(list) ? list : []),
    );
  }, []);
  const tasks = groupTasks(workflows);
  const selected = chosen || tasks[0]?.current.id || "";

  const tools = [
    {
      title: t("advanced.tool.library.title"),
      body: t("advanced.tool.library.body"),
      action: onLibrary,
      label: t("advanced.tool.library.label"),
    },
    {
      title: t("advanced.tool.record.title"),
      body: t("advanced.tool.record.body"),
      action: onRecord,
      label: t("advanced.tool.record.label"),
    },
    {
      title: t("advanced.tool.runner.title"),
      body: t("advanced.tool.runner.body"),
      action: onRunner,
      label: t("advanced.tool.runner.label"),
    },
    {
      title: t("advanced.tool.phone.title"),
      body: t("advanced.tool.phone.body"),
      action: onPhone,
      label: t("advanced.tool.phone.label"),
    },
    {
      title: t("advanced.tool.setup.title"),
      body: t("advanced.tool.setup.body"),
      action: onSetup,
      label: t("advanced.tool.setup.label"),
    },
  ];

  return (
    <div className="content simple">
      <PageHead
        title={t("advanced.title")}
        sub={t("advanced.sub")}
      />
      <section className="advanced-tool">
        <div>
          <h2>{t("advanced.exact_checks.title")}</h2>
          <p>{t("advanced.exact_checks.body")}</p>
        </div>
        {tasks.length > 0 ? (
          <div className="advanced-picker">
            <Field label={t("advanced.exact_checks.workflow")} htmlFor={`${id}-task`}>
              <select
                id={`${id}-task`}
                className="input"
                value={selected}
                onChange={(event) => setChosen(event.target.value)}
              >
                {tasks.map((task) => (
                  <option key={task.key} value={task.current.id}>
                    {task.current.name}
                  </option>
                ))}
              </select>
            </Field>
            <Button disabled={!selected} onClick={() => onExactChecks(selected)}>
              {t("advanced.exact_checks.open")}
            </Button>
          </div>
        ) : (
          <p className="simple-sub">{t("advanced.exact_checks.record_first")}</p>
        )}
      </section>
      {tools.map((tool) => (
        <section className="advanced-tool" key={tool.title}>
          <div>
            <h2>{tool.title}</h2>
            <p>{tool.body}</p>
          </div>
          <Button onClick={tool.action}>{tool.label}</Button>
        </section>
      ))}
    </div>
  );
}
