"""Run an agent once, then repeat its work with no agent and no YAML.

Run 1 calls the agent and compiles what it did. Run 2 replays the program with
new values in 0 agent calls. Run 3 repeats Run 2's record and is skipped.

    python examples/zero_yaml_wrap_compile.py

The in-memory form below stands in for a page so this runs anywhere. With a
real browser pass ``openadapt.PlaywrightDriver(page, reopen_url=...,
reopen_fields=...)`` instead; ``reopen_url`` is where a person would reopen
the saved record and ``reopen_fields`` where each field shows on it. Make
the page with ``browser.new_context().new_page()``: the record is reopened
in a second tab, which a page from ``browser.new_page()`` can't open.
"""

import tempfile

from openadapt.auto_compile import auto_compile


class Form:
    """A tiny form: fill fields, click #save, read the screen, reopen a record.

    Like many apps, the banner after a save repeats what was typed. Only
    reopening the record shows what was stored, so that is what is checked.
    """

    def __init__(self, saved):
        self.saved, self.values, self.screen = saved, {}, "Name * Email * (* required)"

    def fill(self, target, value):
        self.values[target] = value

    def click(self, target):
        self.saved.append(dict(self.values))
        self.screen = "Contact saved: " + " ".join(self.values.values())

    def screen_text(self):
        return self.screen

    def reopen_text(self, params):
        # Each field's own stored value, not the page text: the same text can
        # show elsewhere on a page (a help footer) after the store dropped it.
        for record in self.saved:
            if record.get("#email") == params["email"]:
                return dict(record)
        return {}


def agent(driver, params):
    """Stands in for a model-driven agent (Browser Use, a Playwright script...)."""
    print("  agent called")
    driver.fill("#name", params["name"])
    driver.fill("#email", params["email"])
    driver.submit("#save")  # the one save; on_before_commit may refuse it


saved = []
compiler = auto_compile(
    agent,
    workflow_id="new-contact",
    cache_dir=tempfile.mkdtemp(),
    key=("email",),
    on_before_commit=lambda card: print("  save card:", dict(card.fields)) or True,
)
runs = [
    {"name": "Ada Lovelace", "email": "ada@example.org"},
    {"name": "Grace Hopper", "email": "grace@example.org"},
    {"name": "Grace Hopper", "email": "grace@example.org"},
]
for n, params in enumerate(runs, 1):
    result = compiler.run(Form(saved), params)
    print(
        f"Run {n}: {result.outcome.value} ({result.mode}, {result.agent_calls} agent calls)"
    )
    print(f"  receipt {result.receipt.sha256[:16]} {result.receipt.integrity}")
print(f"{len(saved)} records saved")
